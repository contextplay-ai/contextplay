#!/bin/sh
# Build and verify local optional packages without publishing to a registry.
set -eu

if [ "$#" -ne 1 ]; then
    echo "Usage: bindings/package.sh OUTPUT_DIR" >&2
    exit 2
fi
root=$(CDPATH='' cd "$(dirname "$0")/.." && pwd -P)
python=${CONTEXTPLAY_NATIVE_PYTHON:-"$root/.venv/bin/python"}
python=$("$python" -I -c 'import sys; print(sys.executable)')
node_platform=$(node -p 'process.platform + "-" + process.arch')
case "$(uname -s):$(uname -m):$node_platform" in
    Darwin:arm64:darwin-arm64) library_suffix=dylib; rust_target=aarch64-apple-darwin ;;
    Linux:x86_64:linux-x64) library_suffix=so; rust_target=x86_64-unknown-linux-gnu ;;
    *) echo "Use a native macOS arm64 or glibc Linux x86_64 toolchain." >&2; exit 1 ;;
esac
if [ "$("$python" -I -m maturin --version)" != "maturin 1.16.0" ]; then
    echo "Install maturin==1.16.0 into CONTEXTPLAY_NATIVE_PYTHON." >&2
    exit 1
fi
"$python" -I -c 'import sys, sysconfig
if sys.implementation.name != "cpython" or sys.version_info < (3, 11) or sysconfig.get_config_var("Py_GIL_DISABLED"):
    sys.exit("Use a GIL-enabled CPython 3.11 or later.")'
node -e 'if (Number(process.versions.node.split(".")[0]) < 20 || Number(process.versions.napi) < 8) process.exit(1)'
mkdir -p "$1"
output=$(CDPATH='' cd "$1" && pwd -P)
stage=$(mktemp -d "$output/.native-build.XXXXXXXX")
trap 'rm -rf "$stage"' EXIT
export SOURCE_DATE_EPOCH=${SOURCE_DATE_EPOCH:-315532800}
unset NODE_OPTIONS NODE_PATH
mkdir "$stage/artifacts" "$stage/node" "$stage/consumer"

cd "$root/bindings/python"
CARGO_TARGET_DIR="$stage/python-target" "$python" -I -m maturin build \
    --locked --release --strip --target "$rust_target" --compatibility linux \
    --interpreter "$python" --out "$stage/artifacts"
set -- "$stage/artifacts"/contextplay_plan_native-*-cp311-abi3-*.whl
if [ "$#" -ne 1 ] || [ ! -f "$1" ]; then
    echo "Build did not produce one CPython 3.11 abi3 wheel." >&2
    exit 1
fi
wheel=$1

cd "$root/bindings/node"
set --
if [ "$node_platform" = darwin-arm64 ]; then
    # Keep the Mach-O install name independent of the temporary build directory.
    set -- -C link-arg=-Wl,-install_name,@rpath/contextplay_plan.node
fi
cargo rustc --manifest-path Cargo.toml --target-dir "$stage/node-target" \
    --target "$rust_target" --locked --release -- "$@"
cp "$stage/node-target/$rust_target/release/libcontextplay_plan_node.$library_suffix" \
    "$stage/node/contextplay_plan.node"
cp index.cjs "$root/LICENSE" "$root/NOTICE" "$stage/node/"
node - "$stage/node/package.json" <<'JS'
const fs = require('node:fs');
const metadata = require('./package.json');
metadata.os = [process.platform];
metadata.cpu = [process.arch];
if (process.platform === 'linux') {
    metadata.libc = ['glibc'];
}
fs.writeFileSync(process.argv[2], JSON.stringify(metadata, null, 2) + '\n');
JS
package=$(cd "$stage/node" && npm pack --ignore-scripts --offline --silent --pack-destination "$stage/artifacts")
tgz="$stage/artifacts/${package%.tgz}-$node_platform.tgz"
mv "$stage/artifacts/$package" "$tgz"

"$python" -I -m venv "$stage/venv"
"$stage/venv/bin/python" -I -m pip --isolated install --disable-pip-version-check --no-index --no-deps "$wheel"
npm --prefix "$stage/consumer" install --offline --ignore-scripts --no-audit --no-fund --no-package-lock "$tgz"
cd "$stage/consumer"
cp "$root/bindings/smoke.cjs" .
"$stage/venv/bin/python" -I "$root/bindings/smoke.py" "$root/sdk/fixtures"
node smoke.cjs "$root/sdk/fixtures"

for artifact in "$wheel" "$tgz"; do
    mv "$artifact" "$output/"
done
printf '%s\n' "$output/${wheel##*/}" "$output/${tgz##*/}"
