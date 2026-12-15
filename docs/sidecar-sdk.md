# Async SDK sidecar clients

Use the sidecar clients when a trusted local process hosts bounded replay planning
or registered rendering. The existing in-process and subprocess APIs remain
available. A sidecar call uses one connection to an operator-configured Unix socket.

The socket path must be absolute and canonical, including parent directories.
The immediate directory must be mode `0700` and the socket mode `0600`, both
owned by the caller's effective user. Supply the same 32-byte secret to the host
and the SDK. If the host uses Base64 in its environment, decode it before
constructing the client. Keep socket configuration and keys outside documents
and workflow inputs.

## Python

```python
import base64
import os
from pathlib import Path

from contextplay.sidecar import Sidecar

client = Sidecar(
    Path(os.environ["SIDECAR_SOCKET"]),
    base64.b64decode(os.environ["SIDECAR_KEY"], validate=True),
    timeout=5.0,
)

decision = await client.plan(plan_document)
report = await client.render(render_document)
```

The timeout is in seconds. Cancel the surrounding asyncio task to close a
pending connection. Cancellation propagates as `asyncio.CancelledError`.

## TypeScript

```ts
import { Sidecar } from "@contextplay/sdk/sidecar";

const client = new Sidecar(
  process.env.SIDECAR_SOCKET!,
  Buffer.from(process.env.SIDECAR_KEY!, "base64"),
  5000,
);

const controller = new AbortController();
const decision = await client.plan(planDocument, controller.signal);
const report = await client.render(renderDocument, controller.signal);
```

The timeout is in milliseconds. Pass an optional `AbortSignal` to either
operation. Cancellation closes the connection and rejects with the signal's
reason.

## Authentication and validation

Each call checks the host's authenticated challenge before sending the document.
The request and response are authenticated independently and bound to fresh
client and host nonces. The client half-closes its write stream and requires
the host to close after the single authenticated response. The default five
second deadline includes waiting for closure. Requests are capped at 256 KiB,
plan responses at 257 KiB and render responses at 16 MiB.

Both clients use the SDK's existing decision and renderer report validators.
Invalid documents and controlled rejections use the existing result types.
Unsafe socket metadata, timeouts, transport failures and invalid responses
raise or reject with `PlannerUnavailable` from the planner module. A failed
request ends at the socket boundary.
