"""Normalize the contents and then format a shipping label."""

import logging


def extract(entry: str) -> str:
    """Normalize the parcel contents."""
    return entry.strip().title()


def write(text: str, instruction: str = "FRAGILE") -> str:
    """Format a label with its handling instruction."""
    return f"{instruction} | {text}"


def run(entry: str = "  glass laboratory jars  ") -> str:
    """Pass the normalized contents into the label step."""
    return write(extract(entry))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())
