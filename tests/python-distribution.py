"""Verify the public Python artifacts without importing the checkout."""

from argparse import ArgumentParser
from email.parser import BytesParser
from pathlib import Path, PurePosixPath
from subprocess import check_output
import tarfile
import tomllib
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = "sdk/python/contextplay/"
LEGAL = {"LICENSE", "NOTICE"}


def verify(directory: Path) -> None:
    """Check the exact contents and published metadata of a wheel and sdist."""
    metadata = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    name, version = metadata["name"], metadata["version"]
    release = f"{name}-{version}"
    tracked = check_output(["git", "ls-files", "-z", PACKAGE], cwd=ROOT).decode().split("\0")
    sources = {path for path in tracked if path.endswith(".py")}
    assert f"{PACKAGE}__init__.py" in sources
    sources.add(f"{PACKAGE}py.typed")
    info = release + ".dist-info/"
    wheel_metadata = info + "METADATA"
    with ZipFile(directory / f"{release}-py3-none-any.whl") as wheel:
        entries = wheel.namelist()
        expected = {path.removeprefix("sdk/python/") for path in sources}
        expected |= {wheel_metadata, info + "RECORD", info + "WHEEL"}
        expected |= {info + "licenses/" + path for path in LEGAL}
        assert set(entries) == expected and len(entries) == len(expected)
        published = wheel.read(wheel_metadata)

    with tarfile.open(directory / f"{release}.tar.gz", "r:gz") as sdist:
        members = sdist.getmembers()
        # Hatchling also copies the source repository's public VCS ignore file.
        expected = sources | LEGAL | {".gitignore", "pyproject.toml", metadata["readme"], "PKG-INFO"}
        assert {member.name for member in members} == {f"{release}/{path}" for path in expected}
        assert len(members) == len(expected)
        assert all(member.isfile() and ".." not in PurePosixPath(member.name).parts for member in members)
        package_info = sdist.extractfile(f"{release}/PKG-INFO")
        assert package_info is not None and package_info.read() == published

    headers = BytesParser().parsebytes(published)
    assert headers["Name"] == name and headers["Version"] == version
    assert headers["Requires-Python"] == metadata["requires-python"]
    assert headers["License-Expression"] == "Apache-2.0"
    assert set(headers.get_all("License-File")) == LEGAL
    assert set(headers.get_all("Provides-Extra")) == set(metadata["optional-dependencies"])
    assert set(headers.get_all("Project-URL")) == {
        f"{label}, {url}" for label, url in metadata["urls"].items()
    }
    assert headers["Description-Content-Type"] == "text/markdown"
    assert headers.get_payload().strip() == (ROOT / metadata["readme"]).read_text().strip()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    verify(parser.parse_args().directory)
