# Restricted local planner and renderer sidecar

Build the standalone Rust host and start it with an operator-controlled
configuration.

```sh
cargo build --locked --bin contextplay-sidecar
target/debug/contextplay-sidecar --config sidecar.yaml
```

```yaml
socket: /absolute/private/path/contextplay.sock
key_env: CP_SOCKET_KEY
max_connections: 8
timeout_ms: 5000
```

Provision a fresh random 32-byte key in standard Base64 through the named
environment variable. Supply the same key to the local SDK client. The
socket path must be absolute and its canonical parent must be owned by the
sidecar's effective Unix user and have mode `0700`. Use the resolved path
when the operating system provides an alias such as `/tmp`. The socket is
created with mode `0600`. An existing path blocks startup. At shutdown,
cleanup checks that the directory and socket still match the recorded inode
identities before removing the socket.

The process emits `ContextPlay sidecar ready` on standard error when it can
accept connections. It checks that the peer's Unix effective user ID matches
its own. The connection limit accepts values from 1 through 32 and applies
from server acceptance. Extra clients may wait in the kernel backlog until
a slot opens. The deadline accepts values from 1 through 60000 milliseconds
and starts when a connection is accepted. It covers reads, authentication,
compute and response writing. A timed-out request retains its slot until
blocking computation and response authentication finish. Client-side
deadlines can also bound time waiting for server acceptance. SIGINT and
SIGTERM stop admission and allow up to five seconds for active connections
to drain before socket cleanup.

## CP01 framing

Each socket carries one request. Lengths are unsigned 32-bit big-endian
integers. All HMAC tags are 32 raw bytes, using HMAC-SHA-256 and the
configured key. The ASCII domain strings below are concatenated directly
with the following bytes.

| Direction | Bytes |
|---|---|
| Client hello | `C = CP01 \| operation byte \| 32-byte client nonce` |
| Server challenge | `S = 32-byte server nonce`, then HMAC over `server \| C \| S` |
| Client request | `Q = input length \| raw input`, then HMAC over `request \| C \| S \| Q` |
| Server response | `R = output length \| raw output`, then HMAC over `response \| C \| S \| request tag \| R` |

Operation byte 1 invokes pure plan admission and byte 2 invokes pure
rendering. The client authenticates the challenge before sending its input.
After the request tag the client half-closes its write side. The server
requires EOF before running either operation. The input limit is 262144
bytes. The plan response limit is 263168 bytes, and the render response
limit is 16777216 bytes. Invalid authentication, framing and trailing bytes
close the connection before the server sends a response frame. Backlog
exhaustion can delay or reject new connections. A deadline during a
response write can leave a partial frame. Clients must verify a complete
response and its authentication tag before using the output.

The host preserves the planner and renderer's existing JSON decisions
and does not run workflows or call a provider. The socket is local and
authenticated. The host assumes processes sharing its effective Unix user
can access paths available to that user. Frame bodies travel in plaintext.
A same-UID proxy able to relay both ends can read the bodies. HMAC protects
the authenticity and integrity of messages.

Run the Rust framing unit tests with
`cargo test --locked --bin contextplay-sidecar`.
