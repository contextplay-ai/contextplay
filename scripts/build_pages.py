"""Assemble static public files for any GitHub Pages project prefix."""

from __future__ import annotations

import argparse
import json
from html import escape
from pathlib import Path
import re
import shutil
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import markdown

ROOT = Path(__file__).resolve().parents[1]
BRAND_ASSET_TYPES = {".css", ".js", ".json", ".svg", ".png", ".woff2", ".txt"}


def render(source: Path) -> tuple[str, str]:
    """Resolve handbook Markdown links without rewriting code samples."""
    text = source.read_text()
    if source.name == "README.md":
        # The generated handbook already has its own masthead.
        text = text.removeprefix('<img src="site/mark.svg" width="54" alt="ContextPlay">')
    title = next((line[2:] for line in text.splitlines() if line.startswith("# ")), source.stem)
    if re.search(r"(?im)^\s*(?:```|~~~)mermaid", text):
        raise ValueError(f"Compile the architecture diagram in {source.name}")
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "toc", "sane_lists"])
    body = re.sub(r'href="([\w.-]+)\.md(?=[#"])', r'href="\1.html', body)
    # GitHub preserves consecutive separators in heading anchors. Markdown folds them.
    body = re.sub(r'(href="[\w.-]*#[^"]+)"', lambda m: re.sub("-{2,}", "-", m[1]) + '"', body)
    return title, body.replace('href="README.html', 'href="index.html')


def build(output: Path) -> None:
    """Publish the landing page, brand guide, interactive guide and handbook."""
    docs = ROOT / "docs"
    guides = sorted(docs.glob("*.md"))
    if not (docs / "README.md").is_file():
        raise ValueError("Run git submodule update --init --recursive before building")
    output.mkdir(parents=True)
    handbook = output / "docs/handbook"
    handbook.mkdir(parents=True)
    for name in ("index.html", "styles.css", "brand.html"):
        shutil.copyfile(ROOT / "website" / name, output / name)
    brand_assets = ROOT / "website/brand"
    if brand_assets.is_symlink() or not brand_assets.is_dir():
        raise ValueError("Expected a local website/brand directory")
    (output / "brand").mkdir()
    with ZipFile(output / "brand/contextplay-brand-kit.zip", "w") as kit:
        for asset in sorted(brand_assets.iterdir()):
            if (asset.name.startswith(".") or asset.suffix not in BRAND_ASSET_TYPES
                    or asset.is_symlink() or not asset.is_file()):
                continue
            published = output / "brand" / asset.name
            shutil.copyfile(asset, published)
            if asset.name not in {"styles.css", "guide.js"}:
                entry = ZipInfo(asset.name)
                entry.create_system = 3
                entry.external_attr = 0o100644 << 16
                kit.writestr(entry, published.read_bytes(), compress_type=ZIP_DEFLATED)
    for name in ("styles.css", "docs.js"):
        shutil.copyfile(docs / "site" / name, output / "docs" / name)
    # Keep the docs mount self-contained when served under a project prefix.
    (output / "docs/fonts").mkdir()
    for font in ("manrope", "fraunces-italic", "plex-mono"):
        for suffix in (".woff2", "-OFL.txt"):
            name = font + suffix
            shutil.copyfile(docs / "site/fonts" / name, output / "docs/fonts" / name)
    for directory in (output, output / "docs"):
        shutil.copyfile(ROOT / "web/dist/mark.svg", directory / "mark.svg")
    guide = (docs / "site/index.html").read_text()
    guide = guide.replace("https://contextplay-ai.github.io/contextplay/docs/handbook/", "./handbook/")
    guide = guide.replace('<a href="#overview" class="brand"', '<a href="../" class="brand"')
    guide = guide.replace('<a href="#operations">Operations</a>',
                          '<a href="#operations">Operations</a><a href="./handbook/">Full handbook ↗</a>')
    (output / "docs/index.html").write_text(guide)
    shutil.copyfile(ROOT / "website/handbook.css", handbook / "book.css")
    shutil.copyfile(ROOT / "website/handbook.js", handbook / "book.js")
    for name in ("LICENSE", "NOTICE", "evidence/capture.json", "evidence/campaign.json"):
        (handbook / name).parent.mkdir(exist_ok=True)
        shutil.copyfile(docs / name, handbook / name)
    (handbook / "diagrams").mkdir()
    for name in json.loads((docs / "diagrams/sources.json").read_text()):
        path = docs / "diagrams" / f"{name}.svg"
        if not re.fullmatch(r"[a-z][a-z0-9-]+", name) or path.is_symlink():
            raise ValueError("Invalid diagram path")
        shutil.copyfile(path, handbook / "diagrams" / path.name)
    screenshots = docs / "screenshots"
    if screenshots.is_dir() and not screenshots.is_symlink():
        (handbook / "screenshots").mkdir()
        for path in sorted(screenshots.glob("*.png")):
            if not re.fullmatch(r"[a-z][a-z0-9-]+\.png", path.name) or path.is_symlink():
                raise ValueError("Invalid screenshot path")
            shutil.copyfile(path, handbook / "screenshots" / path.name)
    articles = {"index" if p.stem == "README" else p.stem: render(p) for p in guides}
    catalog = "".join(f'<li><a href="{slug}.html">{escape(title)}</a></li>'
                      for slug, (title, _) in sorted(articles.items(), key=lambda row: row[1][0].lower())
                      if slug != "index")
    for slug, (title, body) in articles.items():
        script = '<script src="book.js" defer></script>' if slug == "index" else ""
        if slug == "index":
            body += f'''<h2 id="all">All guides</h2>
<div class="catalog-search" hidden><label for="guide-filter">Find a guide</label>
<input type="search" id="guide-filter" placeholder="Filter by title">
<p id="guide-count" role="status"></p></div>
<ul class="catalog">{catalog}</ul>'''
        (handbook / f"{slug}.html").write_text(f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · ContextPlay</title><link rel="stylesheet" href="../styles.css">
<link rel="stylesheet" href="book.css"><link rel="icon" type="image/svg+xml" href="../mark.svg">{script}</head><body>
<a class="skip" href="#main">Skip to content</a>
<header class="header"><div class="header-inner"><a class="brand" href="../../"><img class="brand-symbol" src="../mark.svg" width="26" height="26" alt="">ContextPlay</a>
<nav aria-label="Handbook navigation"><a href="../">Quickstart</a><a href="./">Handbook</a><a href="./#all">All guides</a></nav></div></header>
<main id="main">{body}</main></body></html>""")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for public files")
    build(parser.parse_args().output)
