"""Compile reviewed diagrams to self-contained SVG using an offline Chromium page."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
import logging
from pathlib import Path
import re
import xml.etree.ElementTree as ET

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[1]
MERMAID_SHA256 = "d0830a6c05546e9edb8fe20a8f545f3e0dc7c4c3134d584bad9c13a99d7a71e0"


def compile_diagrams(bundle: Path) -> None:
    """Render the handbook and example catalogs without loading remote assets."""
    if sha256(bundle.read_bytes()).hexdigest() != MERMAID_SHA256:
        raise ValueError("Expected the reviewed Mermaid 11.12.2 browser bundle")
    with sync_playwright() as playwright, playwright.chromium.launch() as browser:
        page = browser.new_page(viewport={"width": 2200, "height": 1600})
        page.route("**/*", lambda route: route.abort())
        page.add_script_tag(path=bundle)
        page.evaluate("""() => mermaid.initialize({
          startOnLoad:false, securityLevel:"strict", deterministicIds:true,
          deterministicIDSeed:"contextplay", htmlLabels:false, theme:"base",
          flowchart:{htmlLabels:false,curve:"basis",nodeSpacing:32,rankSpacing:40,padding:14},
          themeVariables:{fontFamily:"Arial, sans-serif",fontSize:"16px",
            primaryColor:"#f2edff",primaryBorderColor:"#6349b1",primaryTextColor:"#251e39",
            secondaryColor:"#ddf7f0",tertiaryColor:"#f8f6ff",lineColor:"#645884",
            edgeLabelBackground:"#ffffff",actorBkg:"#f1edff",actorBorder:"#6349b1"}
        })""")
        for directory in (ROOT / "docs/diagrams", ROOT / "examples/diagrams"):
            catalog = json.loads((directory / "sources.json").read_text())
            for name, graph in catalog.items():
                if not re.fullmatch(r"[a-z][a-z0-9-]+", name):
                    raise ValueError(name)
                svg = page.evaluate("""async ([id, source, title]) => {
                  const {svg} = await mermaid.render(id, source);
                  const xml = new DOMParser().parseFromString(svg,"image/svg+xml");
                  const root = xml.documentElement;
                  const caption = xml.createElementNS("http://www.w3.org/2000/svg","title");
                  caption.textContent = title;
                  root.prepend(caption);
                  const [, , w, h] = root.getAttribute("viewBox").split(/\\s+/).map(Number);
                  root.setAttribute("width",Math.ceil(w));
                  root.setAttribute("height",Math.ceil(h));
                  root.removeAttribute("style");
                  return new XMLSerializer().serializeToString(root);
                }""", ["cp-" + name, graph["source"], graph["alt"]])
                digest = sha256(graph["source"].encode()).hexdigest()
                svg = svg.replace("<svg ", f'<svg data-source-sha256="{digest}" ', 1)
                ET.fromstring(svg)
                out = directory / (name + ".svg")
                out.write_text(svg + "\n")
                graph["svg_sha256"] = sha256(out.read_bytes()).hexdigest()
                logging.info("Compiled %s", out.relative_to(ROOT))
            (directory / "sources.json").write_text(json.dumps(catalog, indent=2, ensure_ascii=False) + "\n")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    compile_diagrams(parser.parse_args().bundle)
