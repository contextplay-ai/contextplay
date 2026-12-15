#!/usr/bin/env python3
"""Run the bounded offline replay capacity campaign and print measured statistics."""

from __future__ import annotations

import argparse
import json

from contextplay.campaign import CampaignConfig, Scheduler


def main() -> int:
    """Load a YAML profile or run the default 80,000-trial synthetic campaign."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Optional synthetic campaign YAML profile")
    args = parser.parse_args()
    config = CampaignConfig.from_yaml(args.config) if args.config else CampaignConfig()
    print(json.dumps(Scheduler(config).run(), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
