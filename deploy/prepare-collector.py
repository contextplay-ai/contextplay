"""Derive the optional split collector policy from the shipped team settings."""

from __future__ import annotations

import argparse
import stat
from pathlib import Path

import yaml


def prepare(state: Path) -> None:
    """Write a new role and policy file without modifying the baseline settings."""
    if not state.is_absolute() or not state.is_dir() or stat.S_IMODE(state.stat().st_mode) & 0o077:
        raise ValueError("State must be an existing absolute owner-private directory")
    source = Path(__file__).with_name("team.yaml")
    config = yaml.safe_load(source.read_text(encoding="utf-8"))
    author = next(member for tenant in config["tenants"] for member in tenant["members"] if member["actor"] == "author")
    author["roles"].append("collector")
    config["collector"] = {"enabled": True, "split": True}
    output = state / "collector-team.yaml"
    with output.open("x", encoding="utf-8") as target:
        yaml.safe_dump(config, target, sort_keys=False)
    output.chmod(0o444)


def main() -> None:
    """Prepare a split collector policy in an initialized pilot directory."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("state", type=Path)
    args = parser.parse_args()
    try:
        prepare(args.state)
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
