#!/usr/bin/env bash
# Test scripts create their own unprivileged PostgreSQL clusters.
set -euo pipefail
postgres_bin=/usr/lib/postgresql/16/bin
for binary in initdb pg_ctl psql pg_dump pg_restore; do
    if [[ ! -x "$postgres_bin/$binary" ]]; then
        sudo apt-get update
        sudo apt-get install -y --no-install-recommends postgresql-16 postgresql-client-16
        break
    fi
done
test "$(id -u)" -ne 0
for binary in initdb pg_ctl psql pg_dump pg_restore; do
    test -x "$postgres_bin/$binary"
done
"$postgres_bin/initdb" --version
printf '%s\n' "$postgres_bin" >> "${GITHUB_PATH:?GITHUB_PATH must point to the runner path file}"
