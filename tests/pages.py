"""Check every internal route and fragment in the assembled Pages project."""

from __future__ import annotations

from html.parser import HTMLParser
import logging
from pathlib import Path
import sys
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile


class Page(HTMLParser):
    """Collect element IDs and local links without running document scripts."""

    def __init__(self, path: Path) -> None:
        """Read the generated page at its published relative location."""
        super().__init__()
        self.ids: set[str] = set()
        self.links: set[str] = set()
        self.feed(path.read_text())
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Collect anchors, script paths and linked styles."""
        for key, value in attrs:
            if key == "id" and value:
                self.ids.add(value)
            if key in ("href", "src") and value:
                self.links.add(value)


def verify(root: Path) -> None:
    """Reject missing files, project prefix escapes and broken anchors."""
    root = root.resolve()
    pages = {path: Page(path) for path in root.rglob("*.html")}
    assert root / "index.html" in pages
    assert root / "brand.html" in pages
    assert "./brand.html" in pages[root / "index.html"].links
    assert "./brand/contextplay-brand-kit.zip" in pages[root / "brand.html"].links
    brand = root / "brand"
    archive = brand / "contextplay-brand-kit.zip"
    assets = sorted(path for path in brand.iterdir() if path.name not in {
        archive.name, "styles.css", "guide.js",
    })
    assert assets
    with ZipFile(archive) as kit:
        assert kit.namelist() == [asset.name for asset in assets]
        static_mark = ElementTree.fromstring(kit.read("mark.svg"))
        motion_mark = ElementTree.fromstring(kit.read("mark-motion.svg"))
        assert static_mark.attrib["viewBox"] == motion_mark.attrib["viewBox"]
        for theme, suffix in (("light", ""), ("dark", "-reverse")):
            for stem in ("mark", "lockup"):
                for ext in ("png", "svg"):
                    assert f"./brand/{stem}{suffix}.{ext}" in pages[root / "brand.html"].links
            for size in (180, 192, 512, 1024):
                name = f"phone-{theme}-{size}.png"
                assert f"./brand/{name}" in pages[root / "brand.html"].links
                png = kit.read(name)
                assert png.startswith(b"\x89PNG\r\n\x1a\n")
                assert png[16:24] == size.to_bytes(4, "big") * 2, name
                assert png[25] == 2, name  # RGB with no alpha channel
        for asset in assets:
            assert kit.read(asset.name) == asset.read_bytes(), asset.name
    assert root / "docs/index.html" in pages
    assert root / "docs/handbook/index.html" in pages
    mark = (root / "mark.svg").read_bytes()
    assert mark == (brand / "mark-motion.svg").read_bytes()
    for font in ("manrope", "fraunces-italic", "plex-mono"):
        for suffix in (".woff2", "-OFL.txt"):
            file = font + suffix
            expected = (brand / file).read_bytes()
            assert expected and expected == (root / "docs/fonts" / file).read_bytes()
            assert expected == (Path(__file__).resolve().parents[1] / "web/dist" / file).read_bytes()
    assert mark == (root / "docs/mark.svg").read_bytes()
    assert mark == (Path(__file__).resolve().parents[1] / "docs/site/mark.svg").read_bytes()
    for page in ("index", "start/first-replay", "quickstarts/python", "quickstarts/langgraph",
                 "gallery/index", "playbook/index", "reference/glossary", "reference/troubleshooting"):
        assert root / "learn" / f"{page}.html" in pages, page
    assert "../../learn/start/first-replay.html" in pages[root / "docs/handbook/start-here.html"].links
    assert "./learn/" in pages[root / "index.html"].links
    # Published links still point at docs/#install, so the lesson keeps that anchor.
    assert {"install", "walkthrough"} <= set(pages[root / "docs/index.html"].ids)
    assert "../learn/" in pages[root / "docs/index.html"].links
    for shelf in ("do", "look-up", "advanced-reference", "your-own-app"):
        assert root / "docs/handbook" / f"{shelf}.html" in pages, shelf
    assert "guide-filter" in pages[root / "docs/handbook/index.html"].ids
    errors = []
    for path, page in pages.items():
        assert "language-mermaid" not in path.read_text(), path
        assert not any(link.split("#")[0].endswith(".md") for link in page.links
                       if not link.startswith("http")), path
        for link in page.links:
            parts = urlsplit(link)
            if parts.scheme in {"https", "http", "mailto"}:
                continue
            dest = (path.parent / unquote(parts.path)).resolve() if parts.path else path
            if dest.is_dir():
                dest /= "index.html"
            if (parts.scheme or parts.netloc or not dest.is_relative_to(root) or not dest.is_file()
                    or parts.fragment and dest in pages and unquote(parts.fragment) not in pages[dest].ids):
                errors.append((path.name, link))
    assert not errors, sorted(errors)
    logging.info("Checked %d generated pages", len(pages))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    verify(Path(sys.argv[1]))
