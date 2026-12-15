"""Draft a handling label for a parcel of glass jars."""

import logging


def model(contents: str) -> str:
    """Render a handling label with the offline fixture model."""
    return f"FRAGILE | {contents}"


def run() -> str:
    """Label the sample parcel."""
    return model("Glass jars")


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())
