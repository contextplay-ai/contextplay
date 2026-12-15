# Sidecar fault checks

Run the sidecar integration suite on Linux or macOS with Python 3.11 or newer.

```sh
cargo build --locked --bin contextplay-sidecar
python3 tests/sidecar-faults.py
```

Pass `--binary /absolute/path/to/contextplay-sidecar` to exercise a locally unpacked release. Keep the checkout available for the shared planner and renderer fixtures. A successful run ends with `sidecar fault checks passed`.

The suite starts the binary with an ephemeral key and a private Unix socket directory. Each case controls its own instance and runs without SDK packages, model providers, application traffic, or administrator privileges.

| Boundary | Evidence |
| --- | --- |
| Startup and socket ownership | Invalid secrets, limits, paths, parent modes, aliases, and occupied paths fail without claiming a listener. An active listener survives another bind attempt. Shutdown removes its socket and preserves a replacement path. |
| Authenticated frames | Both operations return authenticated results. A valid frame at the input limit waits for the client write half to close. Bad versions, operation codes, truncated frames, oversized input and trailing bytes produce no reply. |
| Session binding and logs | Changes to the body or tag, a reflected server tag, and a previously authenticated request fail. The test checks server output for fixture payload, nonce, tag and key material. |
| Admission and recovery | Two open sessions consume the configured limit. A client sending partial data cannot extend the total deadline. A third session receives no challenge until capacity opens, then completes an authenticated request. |

The [planner guide](planner.md) describes the offline decision and render operations used by the fixtures.
