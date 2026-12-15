#!/usr/bin/env bash
# Exercise the packaged clients outside the source tree on an isolated server.
set -euo pipefail
cd "$(dirname "$0")/.."
export GOPROXY=off GOTOOLCHAIN=local GOWORK=off
out=$(mktemp -d /tmp/contextplay-clients.XXXXXXXX)
trap 'rm -rf "$out"' EXIT
go version
javac -version
.venv/bin/python scripts/package-clients.py --output "$out"
.venv/bin/python scripts/package-clients.py --check --output "$out"
# A verified package must fail byte comparison after a local change.
cp "$out/contextplay-jvm.jar" "$out/original.jar"
printf x >>"$out/contextplay-jvm.jar"
if .venv/bin/python scripts/package-clients.py --check --output "$out" >"$out/negative.log" 2>&1; then
  echo "Changed JAR was accepted" >&2
  exit 1
fi
grep -q 'Client package mismatch in contextplay-jvm.jar' "$out/negative.log"
mv "$out/original.jar" "$out/contextplay-jvm.jar"
unzip -q "$out/contextplay-go.zip" -d "$out"
cp sdk/go-client/*_test.go "$out/go-client/"
cp tests/remote/{observe,main}.go "$out/"
cp examples/go/main.go "$out/museum.go"
cp examples/go/stream/main.go "$out/stream.go"
(
  cd "$out/go-client"
  go vet ./...
  go test -race -count=1 -timeout=120s ./...
  go build -o "$out/go" ../main.go
  go build -o "$out/observe-go" ../observe.go
  go build -o "$out/museum-go" ../museum.go
  go build -o "$out/stream-go" ../stream.go
)
jar="$out/contextplay-jvm.jar"
javac --release 25 -proc:none -Xlint:all -Werror -classpath "$jar" -d "$out" \
  sdk/jvm-client/src/test/java/ai/contextplay/*.java tests/remote/{Driver,Observe}.java \
  examples/jvm/Museum.java examples/jvm/stream/StreamMuseum.java
# Match the class directory expected by the shared transport harnesses.
(cd "$out" && unzip -q "$jar" 'ai/contextplay/*')
java -ea -cp "$jar:$out" ai.contextplay.ClientTest
java -ea -cp "$jar:$out" ai.contextplay.ObserverTest
java -ea -cp "$jar:$out" ai.contextplay.StreamTest
node tests/remote/museum.mjs "$out"
node tests/remote/observations.mjs "$out" target/debug/contextplay "${CONTEXTPLAY_PRE_OBSERVER_SERVER:-}"
if [[ "${1:-}" == "--observers-only" ]]; then exit 0; fi
node tests/remote/conformance.mjs "$out"
node tests/kit-clients.mjs "$out"
