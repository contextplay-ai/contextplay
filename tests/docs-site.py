"""Check the ContextPlay static docs under a nested mount in real browsers."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Iterator
from urllib.parse import urlsplit

from playwright.sync_api import Browser, Page, Route, expect, sync_playwright


ROOT = Path(__file__).resolve().parents[1]
HANDBOOK = "https://contextplay-ai.github.io/contextplay/docs/handbook/"
LEARN = "https://contextplay-ai.github.io/contextplay/learn/"
FACT = "Orbit opens at 10:30 in Hall B."
BASELINE = "Visitor information: " + FACT


class QuietHandler(SimpleHTTPRequestHandler):
    """Serve the disposable test tree without per-request log noise."""

    def log_message(self, format: str, *args: object) -> None:
        """Suppress routine HTTP logs."""


@contextmanager
def serve_site() -> Iterator[str]:
    """Mount a standalone copy at a project-style URL without the repository."""
    with TemporaryDirectory(prefix="contextplay-docs-") as directory:
        root = Path(directory)
        shutil.copytree(ROOT / "docs/site", root / "project" / "docs")
        handler = partial(QuietHandler, directory=directory)
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            worker = Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield f"http://127.0.0.1:{server.server_port}/project/docs/"
            finally:
                server.shutdown()
                worker.join()


def verify_document(page: Page, mobile: bool) -> None:
    """Check the lesson: one edit, both scopes, both answers and the next step."""
    expect(page.get_by_role("heading", name="Change the context. Keep the code.", level=1, exact=True)).to_be_visible()
    # Published links still point at docs/#install, so the lesson keeps that anchor.
    expect(page.locator("#install")).to_contain_text("Nothing to install. Synthetic data. Runs in your browser.")
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
    nav = page.get_by_role("navigation", name="Documentation")
    if mobile:
        expect(nav).to_be_hidden()
        page.get_by_role("button", name="Menu", exact=True).click()
    nav.get_by_role("link", name="Make one edit").click()
    assert urlsplit(page.url).fragment == "walkthrough"
    if mobile:
        expect(nav).to_be_hidden()

    # The page loads with the example edit already run in prompt scope.
    scope = page.get_by_role("group", name="Scope")
    expect(scope.get_by_role("radio", name="Prompt scope")).to_be_checked()
    expect(page.locator("#baseline-result")).to_have_text(BASELINE)
    expect(page.locator("#demo-result")).to_have_text("Today: " + FACT)
    expect(page.locator("#source-status")).to_have_text("Did not run. Its output was supplied.")
    expect(page.locator("#demo-summary")).to_have_text("Prompt scope · ran answer · research did not run")

    # A reader's own edit changes only the candidate, and only when it is run.
    field = page.get_by_role("textbox", name="Instruction for the answer step")
    field.fill("Opening times: ")
    expect(page.locator("#demo-result")).to_have_text("Today: " + FACT)
    page.get_by_role("button", name="Run", exact=True).click()
    expect(page.locator("#demo-result")).to_have_text("Opening times: " + FACT)
    expect(page.locator("#candidate-instruction")).to_have_text("Opening times: ")
    expect(page.locator("#baseline-result")).to_have_text(BASELINE)
    baseline, candidate = (page.locator(name).bounding_box() for name in ("#baseline-result", "#demo-result"))
    assert baseline and candidate
    if page.viewport_size["width"] > 550:  # The answers sit side by side, and stack on a phone.
        assert candidate["y"] == baseline["y"] and candidate["x"] > baseline["x"]
    else:
        assert candidate["x"] == baseline["x"] and candidate["y"] > baseline["y"]

    # The same edit in workflow scope runs both steps and keeps both answers.
    scope.get_by_text("Workflow scope").click()
    expect(scope.get_by_role("radio", name="Workflow scope")).to_be_checked()
    expect(page.locator("#source-status")).to_have_text("Ran. Found: " + FACT)
    expect(page.locator("#source-node")).to_have_class("play-node active-node")
    expect(page.locator("#demo-summary")).to_have_text("Workflow scope · ran research, then answer")
    expect(page.locator("#demo-result")).to_have_text("Opening times: " + FACT)
    expect(page.locator("#baseline-result")).to_have_text(BASELINE)
    motion = page.evaluate("""() => {
        document.querySelector('input[value="prompt"]').click();
        return [matchMedia("(prefers-reduced-motion: reduce)").matches,
                ...[...document.querySelectorAll(".play-node")].map(node => node.getAnimations().length)];
    }""")
    assert motion == ([True, 0, 0] if motion[0] else [False, 0, 1])
    expect(page.locator("#source-node")).to_have_class("play-node")

    # Enter submits the edit. An unchanged instruction is reported as such.
    field.fill("Visitor information: ")
    field.press("Enter")
    expect(page.locator("#demo-result")).to_have_text(BASELINE)
    expect(page.locator("#demo-summary")).to_contain_text("matches the baseline")

    # Links are checked by address only. Following one would leave the local mount.
    expect(page.get_by_role("link", name="Continue: install and run your first replay")).to_have_attribute("href", LEARN)
    shelves = page.get_by_label("The four shelves").get_by_role("link")
    expect(shelves).to_have_count(4)
    for index, (name, href) in enumerate((("Learn", LEARN), ("Do", HANDBOOK + "do.html"),
                                          ("Look up", HANDBOOK + "look-up.html"),
                                          ("Internals", HANDBOOK + "advanced-reference.html"))):
        expect(shelves.nth(index)).to_contain_text(name)
        expect(shelves.nth(index)).to_have_attribute("href", href)
    # Core's Pages build rewrites this exact brand link.
    assert '<a href="#overview" class="brand"' in (ROOT / "docs/site/index.html").read_text()
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")


def verify_without_script(browser: Browser, url: str) -> None:
    """With JavaScript off, the page still shows the example edit and both answers."""
    context = browser.new_context(viewport={"width": 320, "height": 700}, java_script_enabled=False)
    try:
        page = context.new_page()
        page.goto(url)
        expect(page.locator("#baseline-result")).to_have_text(BASELINE)
        expect(page.locator("#demo-result")).to_have_text("Today: " + FACT)
        # Playwright text selectors skip noscript, so the note is found by element.
        expect(page.locator("noscript p")).to_be_visible()
        expect(page.get_by_role("link", name="Continue: install and run your first replay")).to_be_visible()
    finally:
        context.close()


def exercise(browser: Browser, url: str, viewport: tuple[int, int], screenshots: Path | None, *, reduced: bool = False) -> None:
    """Ensure all browser requests stay local and relative assets load under the mount."""
    width, height = viewport
    context = browser.new_context(viewport={"width": width, "height": height},
                                  reduced_motion="reduce" if reduced else "no-preference")
    try:
        page = context.new_page()
        errors: list[str] = []
        unexpected: list[str] = []
        page.on("pageerror", lambda error: errors.append(str(error)))

        def enforce_local(route: Route) -> None:
            if route.request.url.startswith(url):
                route.continue_()
            else:
                unexpected.append(route.request.url)
                route.abort()

        page.route("**/*", enforce_local)
        responses = []
        page.on("response", lambda response: responses.append((response.url, response.status)))
        page.goto(url)
        expect(page.locator(".terminal")).to_be_visible()
        if screenshots:
            screenshots.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=screenshots / f"docs-{browser.browser_type.name}-{width}.png")
        verify_document(page, mobile=width <= 820)
        assert (url + "styles.css", 200) in responses
        assert (url + "docs.js", 200) in responses
        assert (url + "mark.svg", 200) in responses
        for font in ("manrope.woff2", "fraunces-italic.woff2", "plex-mono.woff2"):
            assert (url + "fonts/" + font, 200) in responses
        assert not unexpected, unexpected
        assert not errors, errors
    finally:
        context.close()


def main() -> None:
    """Run the docs checks across desktop, tablet, and small mobile layouts."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--screenshots", type=Path)
    args = cli.parse_args()
    with serve_site() as url, sync_playwright() as playwright:
        for engine in (playwright.chromium, playwright.webkit):
            with engine.launch() as browser:
                for viewport in ((1440, 900), (768, 1024), (320, 700)):
                    exercise(browser, url, viewport, args.screenshots)
                    print(f"{engine.name} {viewport[0]}×{viewport[1]}: passed")
                exercise(browser, url, (320, 700), None, reduced=True)
                verify_without_script(browser, url)
                print(f"{engine.name} without JavaScript: passed")


if __name__ == "__main__":
    main()
