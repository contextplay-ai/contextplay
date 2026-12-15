"""Verify live team registry receipts and emit the pinned request for language parity."""

from __future__ import annotations

import asyncio
import json
import sys

from contextplay.platform import PlatformAuthority, PlatformScope


def main() -> None:
    """Read a live test fixture from stdin and print the request shown by the SDK."""
    data = json.load(sys.stdin)
    workflow = data["workflow"]
    scope = PlatformScope(
        "sandbox", "studio", "research", "production", workflow["discovery"]["workflow_digest"], "group-1",
    )
    authority = PlatformAuthority(scope,data["trust"])
    first = authority.install(data["resolve"])
    if first.generation != 0 or first.version != workflow["default_version"]:
        raise ValueError("unexpected initial release")
    peer = PlatformAuthority(scope,data["trust"])
    with peer.run(first.export()) as run:
        built = run.render(workflow["manifest"],"research","gather",entry={"query":"battery storage"})
        notice = data["revocation"]
        if "cursor" in notice:
            async def notices(cursor: str) -> object:
                return {"items":[notice],"next_cursor":notice["cursor"],"more":False}

            async def cannot_resolve() -> object:
                raise OSError("revoked version has no replacement")

            try:
                asyncio.run(peer.sync_invalidations(notices,cannot_resolve))
            except OSError:
                if peer.invalidation_cursor != notice["cursor"]:
                    raise ValueError("notice cursor failed to advance") from None
        else:
            peer.observe_revocation(notice)
        try:
            run.render(workflow["manifest"],"research","gather",entry={"query":"battery storage"})
        except ValueError as error:
            if "revoked" not in str(error):
                raise
        else:
            raise ValueError("revocation did not block the forwarded pin")
    json.dump({"transport":built.transport,"normalized":built.normalized,"provenance":built.provenance},sys.stdout)


if __name__ == "__main__":
    main()
