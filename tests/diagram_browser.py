"""Render the assembled handbook without JavaScript at phone, tablet and desktop widths."""

from __future__ import annotations

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import logging
from pathlib import Path
import sys
from threading import Thread

from playwright.sync_api import Page, sync_playwright


class Silent(SimpleHTTPRequestHandler):
    """Serve the local project tree during the check."""

    def log_message(self, format: str, *args: object) -> None:
        """Suppress per-asset logs."""


def check_vectors(page: Page, root: Path) -> None:
    """Open every drawing directly and check all labels at print size and double zoom."""
    examples = Path(__file__).resolve().parents[1] / "examples/diagrams"
    assets = sorted(examples.glob("*.svg"))
    assert len(assets) >= 6
    for path in [*assets, *(root / "diagrams").glob("*.svg")]:
        page.goto(path.as_uri())
        for media, scale in (("screen", 2), ("print", 1)):
            page.emulate_media(media=media)
            clipped = page.evaluate("""scale => {
                const svg = document.querySelector('svg');
                svg.style.zoom = scale;
                const box = svg.getBoundingClientRect();
                const labels = Array.from(svg.querySelectorAll('text'));
                if (!box.width || !box.height || !labels.length) return ['empty'];
                return labels.filter(label => {
                    const r = label.getBoundingClientRect();
                    return r.width && (r.left < box.left - 1 || r.top < box.top - 1 ||
                        r.right > box.right + 1 || r.bottom > box.bottom + 1);
                }).map(label => label.textContent);
            }""", scale)
            assert not clipped, (path.name, media, clipped)
    logging.info("Verified print and zoom bounds for handbook and example labels")


def check(site: Path) -> None:
    """Confirm each referenced diagram decodes and opens independently at full size."""
    site = site.resolve()
    root = site / "docs/handbook"
    diagrams = {image.name for image in (root / "diagrams").glob("*.svg")}
    assert diagrams
    guides = [p.name for p in root.glob("*.html") if "<img " in p.read_text()]
    handler = partial(Silent, directory=site.parent)
    with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server, sync_playwright() as pw:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            base = f"http://127.0.0.1:{server.server_port}/{site.name}/docs/handbook/"
            for engine in (pw.chromium, pw.webkit):
                with engine.launch() as browser:
                    page = browser.new_page(java_script_enabled=False)
                    page.route("**/*", lambda r: r.continue_() if r.request.url.startswith(base.rsplit(
                        "handbook/", 1)[0]) else r.abort())
                    for width in (320, 768, 1440):
                        page.set_viewport_size({"width": width, "height": 900})
                        seen = set()
                        diagram_page = None
                        for guide in guides:
                            assert page.goto(base + guide).ok
                            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth"), (width, guide)
                            for item in page.locator('main img[src$=".png"]').all():
                                # Screenshots scale to the page and are not linked to a full-size view.
                                assert item.evaluate("""img => img.complete && img.alt && img.naturalWidth > 0 &&
                                  img.height > 0 && img.width <= innerWidth"""), (width, guide)
                            for item in page.locator('main img[src$=".svg"]').all():
                                assert item.evaluate("""img => img.complete && img.alt && img.naturalWidth > 0 &&
                                  img.height > 0 && img.width <= innerWidth && img.parentElement.href === img.src""")
                                seen.add(Path(item.get_attribute("src")).name)
                                diagram_page = guide
                        assert seen == diagrams, seen ^ diagrams
                        logging.info("%s %dpx rendered %d diagrams", engine.name, width, len(seen))
                    # The header logo appears even on pages without diagrams.
                    assert diagram_page is not None
                    assert page.goto(base + diagram_page).ok
                    page.locator('main img[src$=".svg"]').first.click()
                    page.locator("svg").wait_for()
                    with browser.new_context(java_script_enabled=False) as vector_context:
                        vector_context.route("http**://**", lambda route: route.abort())
                        check_vectors(vector_context.new_page(), root)
        finally:
            server.shutdown()
            worker.join()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    check(Path(sys.argv[1]))
