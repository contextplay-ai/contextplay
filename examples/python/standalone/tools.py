"""Look up a parcel destination and format a routing label."""

import logging


def lookup(parcel_id: str) -> str:
    """Read a destination from the local parcel manifest."""
    return {"P-104": "Dock 7"}[parcel_id]


def model(parcel_id: str, destination: str) -> str:
    """Render the destination from the actual lookup result."""
    return f"{parcel_id} | ROUTE TO {destination}"


def run() -> str:
    """Create the routing label for the sample parcel."""
    parcel_id = "P-104"
    return model(parcel_id, lookup(parcel_id))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    logging.info("%s", run())
