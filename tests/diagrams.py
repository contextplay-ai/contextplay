"""Check that every public diagram has a static, self-contained rendering."""

from __future__ import annotations

from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
SVG = "{http://www.w3.org/2000/svg}"


def check_catalog(repo: Path) -> None:
    """Check diagram references, provenance, accessibility and passive SVG elements."""
    directory = repo / "diagrams"
    graphs = json.loads((directory / "sources.json").read_text())
    assert graphs and set(graphs) == {p.stem for p in directory.glob("*.svg")}
    linked = set()
    for guide in [*repo.glob("*.md"), *repo.glob("*/README.md")]:
        body = guide.read_text()
        assert not re.search(r"(?im)^\s*(?:```|~~~)mermaid", body), guide
        linked.update(re.findall(r'!\[[^\]]+\]\((?:\.\./)?diagrams/([\w-]+)\.svg\)', body))
    assert linked == set(graphs), (repo, linked ^ set(graphs))
    for name, graph in graphs.items():
        path = directory / f"{name}.svg"
        assert not path.is_symlink()
        assert sha256(path.read_bytes()).hexdigest() == graph["svg_sha256"], name
        source = path.read_text()
        assert not re.search(r'<!DOCTYPE|<\?|@import|url\(\s*[^#]', source, re.I), path
        root = ET.fromstring(source)
        assert root.tag == SVG + "svg"
        assert root.get("data-source-sha256") == sha256(graph["source"].encode()).hexdigest(), name
        assert root.findtext(SVG + "title") == graph["alt"]
        assert all(int(root.attrib[key]) > 0 for key in ("width", "height"))
        assert root.find(".//" + SVG + "text") is not None
        for element in root.iter():
            assert element.tag.startswith(SVG)
            assert element.tag[len(SVG):] in {
                "tspan", "path", "style", "defs", "g", "rect", "polygon", "circle", "symbol",
                "text", "line", "svg", "marker", "title",
            }, element.tag
            assert not any(key.lower().startswith("on") or key.endswith("href") for key in element.attrib)
    logging.info("Verified %d diagrams in %s", len(graphs), repo.name)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    for folder in ("docs", "examples"):
        check_catalog(ROOT / folder)
