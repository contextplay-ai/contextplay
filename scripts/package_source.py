"""Create a reproducible source distribution from reviewed public project paths."""

from __future__ import annotations

import argparse
from hashlib import sha256
import logging
from pathlib import Path
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
FILES = ".gitignore .gitmodules CHANGELOG.md LICENSE NOTICE REPOSITORIES.md README.md AGENTS.md config.yaml team.example.yaml Cargo.toml Cargo.lock pyproject.toml uv.lock".split()
TREES = ".github bindings contracts crates examples deploy docs ops scripts sdk website src tests web workflows tools tutorials".split()
SKIP = {"target", "node_modules", "__pycache__", ".venv", ".pytest_cache", ".DS_Store", ".ruff_cache"}
EXTENSIONS = set("java go mod md js cjs mjs ts rs py sql json lock toml yaml yml sh css html svg conf txt in".split())


def sources() -> list[Path]:
    """Collect source files and reject links, hidden material and unexpected formats."""
    paths = [Path(item) for item in FILES]
    for companion in ("docs", "examples", "tools", "tutorials"):
        if not (ROOT / companion / "README.md").is_file():
            raise ValueError("Missing companion repository. Run git submodule update --init --recursive")
    for tree in TREES:
        for path in (ROOT / tree).rglob("*"):
            item = path.relative_to(ROOT)
            if tree in {"docs", "examples", "tools", "tutorials"} and item.parts[1] in {".git", ".gitignore", ".github"}:
                continue
            if SKIP.intersection(item.parts) or item.is_relative_to("sdk/typescript/dist"):
                continue
            if path.is_symlink() or any(part.startswith(".") for part in item.parts[1:]):
                raise ValueError(f"Review unexpected path {item}")
            if path.is_dir():
                continue
            if item.parent in {Path("website/brand"), Path("docs/screenshots"), Path("tutorials/brand")} and item.suffix == ".png":
                paths.append(item)
                continue
            if item.parent in {Path("website/brand"), Path("docs/site/fonts"), Path("web/dist")} and item.suffix == ".woff2":
                paths.append(item)
                continue
            if path.name not in {"Dockerfile", "Dockerfile.dockerignore", "LICENSE", "NOTICE", "CORE_REVISION", "core.ref", "py.typed"} and path.suffix[1:] not in EXTENSIONS:
                raise ValueError(f"Review unexpected format {item}")
            paths.append(item)
    for item in paths:
        path = ROOT / item
        if not path.is_file() or path.resolve() != path:
            raise ValueError(f"Expected a regular file at {item}")
    return sorted(paths)


def package(output: Path) -> None:
    """Write one verified archive preserving executable permissions and stable timestamps."""
    paths = sources()
    if output.suffix != ".zip" or output.is_symlink():
        raise ValueError("Select a .zip file")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent) as scratch:
        with ZipFile(scratch, "w") as archive:
            for item in paths:
                path = ROOT / item
                info = ZipInfo(f"contextplay/{item.as_posix()}")
                info.create_system = 3
                info.external_attr = (0o100755 if path.stat().st_mode & 0o111 else 0o100644) << 16
                archive.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED, compresslevel=7)
        with ZipFile(scratch) as archive:
            for item in paths:
                if archive.read(f"contextplay/{item.as_posix()}") != (ROOT / item).read_bytes():
                    raise ValueError(f"Content changed during packaging at {item}")
        scratch.seek(0)
        # Copy only verified bytes, then replace the requested file atomically.
        with NamedTemporaryFile(dir=output.parent, delete=False) as copy:
            copy.write(scratch.read())
        Path(copy.name).replace(output)
    logging.info("%d files, sha256 %s", len(paths), sha256(output.read_bytes()).hexdigest())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    package(parser.parse_args().output)
