"""Hand off a manifest result from a routing researcher to a label writer."""

import logging


def lookup(parcel_id: str) -> str:
    """Read a destination from the local parcel manifest."""
    return {"P-104": "Dock 7"}[parcel_id]


def researcher(parcel_id: str) -> str:
    """Find the parcel's assigned destination."""
    return lookup(parcel_id)


def model(parcel_id: str, destination: str) -> str:
    """Render a dispatch label using the assigned destination."""
    return f"{parcel_id} | DISPATCH TO {destination}"


def writer(parcel_id: str, destination: str) -> str:
    """Create the dispatch label from the researcher's reading."""
    return model(parcel_id, destination)


def run() -> str:
    """Pass the manifest result to the label writer."""
    parcel_id = "P-104"
    destination = researcher(parcel_id)
    return writer(parcel_id, destination)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())
