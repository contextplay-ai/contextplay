"""Probe the authenticated team operation summary without exposing the token."""

import sys
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def main() -> None:
    """Check the team router or the dedicated listener after its startup checks."""
    if sys.argv[1:] == ["collector"]:
        try:
            with urlopen("http://127.0.0.1:8417/v1/projects/studio/events:batch", timeout=4):
                pass
        except HTTPError as error:
            if error.code == 404:
                return
            raise
        raise SystemExit("Collector unexpectedly accepted an intake read")
    token = Path("/run/secrets/CONTEXTPLAY_OPERATOR_TOKEN").read_text().strip()
    request = Request("http://127.0.0.1:8417/v1/projects/studio/operations",
                      headers={"Authorization": f"Bearer {token}"})
    with urlopen(request, timeout=4) as response:
        if response.status != 200:
            raise SystemExit(1)


if __name__ == "__main__":
    main()
