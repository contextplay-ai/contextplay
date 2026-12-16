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
FRAMEWORKS = {
    "LangGraph": ("langgraph", "Open the survey gate at 06:40."),
    "Python": ("python", "FRAGILE | Glass Laboratory Jars"),
    "LangChain": ("langchain", "Open the survey gate at 06:40."),
    "Deep Agents": ("deepagents", "Open the survey gate at 06:40."),
    "Google ADK": ("adk", "Dispatch note: Reserve two Gasket kit GX-42 units."),
    "CrewAI": ("crewai", "Dispatch note: Reserve two Gasket kit GX-42 units."),
}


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
    """Check navigation, scope controls, examples, search, and the operations disclosure."""
    expect(page.get_by_role("heading", name="Change the context. Keep the code.", level=1, exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")
    nav = page.get_by_role("navigation", name="Documentation")
    if mobile:
        expect(nav).to_be_hidden()
        page.get_by_role("button", name="Menu", exact=True).click()
    nav.get_by_role("link", name="Scope walkthrough").click()
    assert urlsplit(page.url).fragment == "walkthrough"
    if mobile:
        expect(nav).to_be_hidden()

    for command in ("cargo install --locked contextplay", "pip install contextplay==0.1.0", "npm install contextplay@0.1.0"):
        expect(page.locator("#install")).to_contain_text(command)

    scope = page.get_by_role("group", name="Replay scope")
    expect(scope.get_by_role("radio", name="Isolated prompt")).to_be_checked()
    expect(page.locator("#demo-result")).to_have_text("Close the survey gate at 06:40.")
    expect(page.locator("#source-status")).to_have_text("Skipped")
    expect(page.locator("#demo-summary")).to_contain_text("1 model call")
    scope.get_by_text("Full workflow").click()
    expect(scope.get_by_role("radio", name="Full workflow")).to_be_checked()
    expect(page.locator("#source-status")).to_have_text("Runs from the tide board entry")
    expect(page.locator("#demo-summary")).to_contain_text("2 model calls")
    expect(page.locator("#demo-input")).to_have_text("06:40")
    motion = page.evaluate("""() => {
        document.querySelector('input[value="prompt"]').click();
        return [matchMedia("(prefers-reduced-motion: reduce)").matches,
                ...[...document.querySelectorAll(".play-node")].map(node => node.getAnimations().length)];
    }""")
    assert motion == ([True, 0, 0] if motion[0] else [False, 0, 1])
    scope.get_by_text("Full workflow").click()
    expect(page.locator("#demo-command")).to_contain_text("langgraph workflow --edit 'Close the survey gate'")
    page.get_by_role("checkbox", name="Use “Close the survey gate”").uncheck()
    expect(page.locator("#demo-result")).to_have_text("Open the survey gate at 06:40.")
    expect(page.locator("#demo-command")).to_contain_text("--edit 'Open the survey gate'")
    page.locator("#walkthrough").get_by_role("button", name="Copy").click()
    expect(page.locator("#copy-status")).not_to_have_text("")
    expect(page.locator("#copy-status")).to_have_text("Command copied." if page.evaluate(
        "() => !window.getSelection().toString()"
    ) else "Command selected. Copy it with your keyboard.")

    for framework, (track, output) in FRAMEWORKS.items():
        button = page.get_by_role("button", name=framework, exact=True)
        button.click()
        expect(button).to_have_attribute("aria-pressed", "true")
        expect(page.locator("#framework-command")).to_contain_text(f"examples/{track}/standalone/chain.py")
        expect(page.locator("#framework-output")).to_have_text(output)
        expect(page.locator("#framework-counts")).to_contain_text("2 model entries")

    page.keyboard.press("Control+k")
    dialog = page.get_by_role("dialog", name="Search docs")
    expect(dialog).to_be_visible()
    query = dialog.get_by_role("searchbox", name="Search documentation")
    query.fill("no_such_contextplay_topic")
    expect(dialog.get_by_role("status")).to_have_text("No matching docs.")
    query.fill("Google ADK")
    dialog.get_by_role("link", name="Google ADK chain").click()
    expect(dialog).not_to_be_visible()
    assert urlsplit(page.url).fragment == "frameworks"
    expect(page.get_by_role("button", name="Google ADK")).to_have_attribute("aria-pressed", "true")
    page.get_by_role("button", name="Search docs").click()
    page.keyboard.press("Escape")
    expect(dialog).not_to_be_visible()

    page.get_by_text("Team pilot and recovery", exact=True).click()
    expect(page.get_by_text("docs/deployment.md", exact=True)).to_be_visible()
    assert page.evaluate("document.documentElement.scrollWidth === window.innerWidth")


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


if __name__ == "__main__":
    main()
