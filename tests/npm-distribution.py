"""Check the public SDK tarball and execute the published Node.js example."""

from __future__ import annotations

import argparse
import json
import logging
from pathlib import Path
import subprocess
import tarfile
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
SDK = ROOT / "sdk/typescript"


def verify(archive: Path) -> None:
    """Require the compiled SDK, declarations and legal files without build-only inputs."""
    package = json.loads((SDK / "package.json").read_text())
    expected = {"LICENSE", "NOTICE", "README.md", "package.json"}
    for source in (SDK / "src").glob("*.ts"):
        expected |= {f"dist/{source.stem}.js", f"dist/{source.stem}.d.ts"}
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        assert len(members) == len(expected)
        assert all(member.isfile() for member in members)
        assert {member.name for member in members} == {"package/" + name for name in expected}
        for name in expected:
            data = bundle.extractfile("package/" + name)
            assert data is not None
            if name == "package.json":
                assert json.loads(data.read()) == package
            else:
                assert data.read() == (SDK / name).read_bytes(), name
    assert all(path.removeprefix("./") in expected for path in package["exports"].values())
    assert package["publishConfig"]["access"] == "public"
    example = (SDK / "README.md").read_text().split("```js\n", 1)[1].split("```", 1)[0]
    with TemporaryDirectory(prefix="contextplay-npm-") as work:
        subprocess.run(["npm", "install", "--offline", "--ignore-scripts", "--no-audit", "--no-fund",
                        "--prefix", work, str(archive.resolve())], cwd=work, check=True, timeout=90)
        types = Path(work) / "consumer.mts"
        types.write_text('import { Experiment, digest } from "@contextplay/sdk";\n'
                         'const key: string = digest({scope: "prompt"});\n'
                         'export { Experiment, key };\n')
        modules = SDK / "node_modules"
        subprocess.run([modules / ".bin/tsc", "--strict", "--noEmit", "--target", "ES2022",
                        "--module", "NodeNext", "--typeRoots", modules / "@types", "--types", "node",
                        types], cwd=work, check=True, timeout=90)
        script = Path(work) / "experiment.mjs"
        script.write_text(example)
        result = subprocess.run(["node", str(script)], cwd=work, capture_output=True,
                                check=True, text=True, timeout=30)
        assert result.stdout.splitlines() == [
            "Open at 06:40 → Close at 06:40", "[ 'writer' ]", "[ 'extract', 'writer' ]",
        ]
    logging.info("Verified %s@%s and its README example", package["name"], package["version"])


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    verify(parser.parse_args().archive)
