"""Generate the container configuration from the offline project defaults."""

from __future__ import annotations

import argparse
from pathlib import Path

import yaml


def configure(source: Path, output: Path) -> None:
    """Preserve project defaults and force the offline and attested worker policy."""
    config = yaml.safe_load(source.read_text(encoding="utf-8"))
    config["listen"] = "0.0.0.0:8417"
    config["database"] = "/var/lib/contextplay/unused-local.sqlite3"
    config["platform"]["allow_ollama"] = False
    config["worker"].update(
        attestation="/run/seals/worker.json",
        verify_key_env="CONTEXTPLAY_WORKER_PUBLIC_KEY",
    )
    output.write_text(yaml.safe_dump(config, allow_unicode=True), encoding="utf-8")


def main() -> None:
    """Generate a pilot configuration from an operator-reviewed project YAML."""
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("source", type=Path)
    cli.add_argument("output", type=Path)
    args = cli.parse_args()
    configure(args.source, args.output)


if __name__ == "__main__":
    main()
