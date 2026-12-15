# Optional native planner packages

The native planner and renderer use the same Rust implementation as the
[subprocess transport](planner.md). Applications install these packages
explicitly and call the native entry points directly. The ordinary Python and
TypeScript SDKs retain their existing installation and transport configuration.
Native calls process supplied bytes in the caller's process. They do not start
a workflow, load credentials, call a provider or open a connection.

## Build and test locally

`scripts/verify.sh --native` runs the local bindings first. On the two
package targets below it also builds and installs the native artifacts.
The release job requires a supported target and verifies both packages.

Use a native macOS arm64 or glibc Linux x86-64 host, Rust 1.100.1 to match
the package workflow, a system C linker, Node.js 20 or later with npm, and
GIL-enabled CPython 3.11 or later. The build uses the existing
Cargo lockfiles and pins maturin to 1.16.0. Warm the Cargo cache first if
building without network access. From the project root, install maturin in a
dedicated build environment.

```sh
python3 -m venv .venv-native
.venv-native/bin/python -m pip install 'maturin==1.16.0'
native_output=$(mktemp -d)
CONTEXTPLAY_NATIVE_PYTHON="$PWD/.venv-native/bin/python" \
    bindings/package.sh "$native_output"
```

The script installs both artifacts into temporary consumers and exercises
the shared planner and renderer fixtures, including malformed byte streams.
The Node check covers CommonJS, ESM and a worker thread. Successful runs place
the two artifacts in the requested output directory. npm packing and both
smoke installs use local files. [maturin distribution guide](https://www.maturin.rs/distribution.html)
[Node-API reference](https://nodejs.org/api/n-api.html)

| Artifact | Install on |
| --- | --- |
| `contextplay_plan_native-0.1.0-cp311-abi3-macosx_11_0_arm64.whl` | Standard CPython 3.11 or later on macOS arm64. The wheel's tag sets macOS 11 as its minimum. |
| `contextplay_plan_native-0.1.0-cp311-abi3-linux_x86_64.whl` | Standard CPython 3.11 or later on compatible glibc Linux x86-64. Match the build runner or use a newer compatible system. The native Linux tag makes no manylinux compatibility claim. |
| `contextplay-plan-native-0.1.0-darwin-arm64.tgz` | Node.js 20 or later on compatible macOS arm64. |
| `contextplay-plan-native-0.1.0-linux-x64.tgz` | Node.js 20 or later on compatible glibc Linux x86-64. Match the build runner or use a newer compatible system. |

Keep the build host platform, toolchain and source revision with the artifacts.
The build uses a fixed default `SOURCE_DATE_EPOCH`. Set it explicitly when
rebuilding artifacts from a job that supplied its own timestamp. The Node
tarball declares its OS and CPU and declares glibc on Linux.

## Load an installed package

Install the wheel or tarball for the current platform by passing its local path
to `python -m pip install --no-index --no-deps` or
`npm install --offline --ignore-scripts`.

```python
from contextplay_plan_native import decide, render
```

```javascript
import { decide, render } from 'contextplay-plan-native';
```

CommonJS uses `require('contextplay-plan-native')`. Both functions take UTF-8
JSON as Python `bytes` or a Node `Buffer` and return the corresponding byte
type. The planner returns a `contextplay-plan-v1` envelope and the renderer
returns a `contextplay-render-v1` envelope. Malformed documents return
`ok: false` with a bounded error code. Use the [restricted host](restricted-host.md)
when the native code needs a separate process boundary.
