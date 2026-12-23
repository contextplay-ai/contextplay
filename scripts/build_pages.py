"""Assemble static public files for any GitHub Pages project prefix."""

from __future__ import annotations

import argparse
import json
import os
from html import escape
from pathlib import Path
import re
import shutil
import subprocess
from urllib.parse import unquote, urlsplit
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import markdown

ROOT = Path(__file__).resolve().parents[1]
BRAND_ASSET_TYPES = {".css", ".js", ".json", ".svg", ".png", ".woff2", ".txt"}
TUTORIALS_REPO = "https://github.com/contextplay-ai/contextplay-tutorials"
# Tutorials sections that become pages under learn/. Everything else stays on GitHub.
LEARN_SECTIONS = (("start", "Start"), ("quickstarts", "Quickstarts"), ("gallery", "Gallery"),
                  ("playbook", "Playbook"), ("reference", "Reference"), ("labs", "Labs"))
LEARN_ASSETS = {".svg", ".png"}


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
    body = re.sub(rf'href="{re.escape(TUTORIALS_REPO)}/blob/main/((?:[\w.-]+/)*[\w.-]+)\.md((?:#[^"]*)?)"',
                  lambda m: 'href="../../learn/{}.html{}"'.format(
                      re.sub(r"(^|/)README$", r"\1index", m[1]), m[2]), body)
    return title, body.replace('href="README.html', 'href="index.html')


def github_slug(value: str, separator: str = "-") -> str:
    """Match GitHub heading anchors so links written for GitHub keep working."""
    value = re.sub(r"[^\w\- ]", "", value.strip().lower())
    return value.replace(" ", separator)


def learn_pages(tutorials: Path) -> dict[Path, Path]:
    """Map each published tutorials Markdown file to its page under learn/."""
    pages = {tutorials / "README.md": Path("learn/index.html")}
    for section, _ in LEARN_SECTIONS:
        for source in sorted((tutorials / section).rglob("*.md")):
            relative = source.relative_to(tutorials).with_suffix(".html")
            pages[source] = relative.with_name("index.html") if source.name == "README.md" else relative
            pages[source] = Path("learn") / pages[source]
    return pages


def render_learn(source: Path, tutorials: Path, pages: dict[Path, Path], revision: str) -> tuple[str, str]:
    """Render a tutorials page, sending links to unpublished files to the pinned GitHub tree."""
    text = source.read_text()
    text = re.sub(r"\A\s*<p align=\"center\">\s*<picture>.*?</picture>\s*</p>\s*", "", text, flags=re.S)
    title = next((line[2:] for line in text.splitlines() if line.startswith("# ")), source.stem)
    if re.search(r"(?im)^\s*(?:```|~~~)mermaid", text):
        raise ValueError(f"Compile the architecture diagram in {source.name}")
    body = markdown.markdown(text, extensions=["tables", "fenced_code", "toc", "sane_lists"],
                             extension_configs={"toc": {"slugify": github_slug}})
    here = pages[source]

    def link(match: re.Match[str]) -> str:
        parts = urlsplit(match[1])
        if parts.scheme or parts.netloc or not parts.path:
            return match[0]
        target = (source.parent / unquote(parts.path)).resolve()
        fragment = f"#{parts.fragment}" if parts.fragment else ""
        if not target.is_relative_to(tutorials.resolve()):
            return match[0]
        if target in pages:
            return 'href="{}{}"'.format(Path(os.path.relpath(pages[target], here.parent)).as_posix(), fragment)
        if target.is_dir() and target / "README.md" in pages:
            return 'href="{}{}"'.format(
                Path(os.path.relpath(pages[target / "README.md"], here.parent)).as_posix(), fragment)
        kind = "tree" if target.is_dir() else "blob"
        return f'href="{TUTORIALS_REPO}/{kind}/{revision}/{target.relative_to(tutorials.resolve()).as_posix()}{fragment}"'

    body = re.sub(r'href="([^"]*)"', link, body)
    return title, body


def learn_revision(tutorials: Path) -> str:
    """Return the pinned tutorials commit, or main outside a submodule checkout."""
    result = subprocess.run(["git", "-C", str(tutorials), "rev-parse", "HEAD"],
                            capture_output=True, text=True, check=False)
    revision = result.stdout.strip()
    return revision if re.fullmatch(r"[0-9a-f]{40}", revision) else "main"


def shell(title: str, body: str, up: str, script: str = "", current: str = "", learn: bool = False) -> str:
    """Wrap rendered Markdown in the handbook chrome. UP is the path back to the site root."""
    sections = ""
    if learn:
        page = ' aria-current="page"'
        links = "".join(f'<a href="{up}learn/{name}/"{page if name == current else ""}>{label}</a>'
                        for name, label in LEARN_SECTIONS if name != "labs")
        sections = f'<nav class="learn-nav" aria-label="Learn">{links}</nav>'
    return f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} · ContextPlay</title><link rel="stylesheet" href="{up}docs/styles.css">
<link rel="stylesheet" href="{up}docs/handbook/book.css"><link rel="icon" type="image/svg+xml" href="{up}docs/mark.svg">{script}</head><body>
<a class="skip" href="#main">Skip to content</a>
<header class="header"><div class="header-inner"><a class="brand" href="{up}"><img class="brand-symbol" src="{up}docs/mark.svg" width="26" height="26" alt="">ContextPlay</a>
<nav aria-label="Handbook navigation"><a href="{up}docs/">Lesson 1</a><a href="{up}learn/">Learn</a><a href="{up}docs/handbook/examples-index.html">Examples</a><a href="{up}docs/handbook/do.html">Do</a><a href="{up}docs/handbook/look-up.html">Look up</a><a href="{up}docs/handbook/advanced-reference.html">Internals</a></nav></div></header>
{sections}<main id="main">{body}</main></body></html>"""


def build_learn(output: Path, tutorials: Path) -> None:
    """Publish the beginner program from the pinned tutorials repository under learn/."""
    if not (tutorials / "README.md").is_file():
        raise ValueError("Run git submodule update --init --recursive before building")
    pages = learn_pages(tutorials)
    revision = learn_revision(tutorials)
    brand = tutorials / "brand"
    for asset in sorted(brand.glob("*")):
        if asset.suffix in LEARN_ASSETS and asset.is_file() and not asset.is_symlink():
            (output / "learn/brand").mkdir(parents=True, exist_ok=True)
            shutil.copyfile(asset, output / "learn/brand" / asset.name)
    for source, destination in pages.items():
        title, body = render_learn(source, tutorials, pages, revision)
        target = output / destination
        target.parent.mkdir(parents=True, exist_ok=True)
        section = destination.parts[1] if len(destination.parts) > 2 else ""
        up = "../" * (len(destination.parts) - 1)
        target.write_text(shell(title, body, up, current=section, learn=True))


def build(output: Path) -> None:
    """Publish the landing page, brand guide, interactive guide, handbook and learning program."""
    docs = ROOT / "docs"
    guides = sorted(docs.glob("*.md"))
    if not (docs / "README.md").is_file():
        raise ValueError("Run git submodule update --init --recursive before building")
    output.mkdir(parents=True)
    build_learn(output, ROOT / "tutorials")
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
    guide = guide.replace("https://contextplay-ai.github.io/contextplay/learn/", "../learn/")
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
        (handbook / f"{slug}.html").write_text(shell(title, body, "../../", script))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path, help="New directory for public files")
    build(parser.parse_args().output)
