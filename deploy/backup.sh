#!/bin/sh
# Use the application role on its Unix socket and mount recovery-only keys for the drill.
set -eu
umask 077
python=/opt/contextplay/.venv/bin/python
tool=/opt/contextplay/team-backup.py

case "${1-}" in
    ""|-h|--help) exec "$python" "$tool" --help ;;
esac
case "${2-}" in
    -h|--help) exec "$python" "$tool" --help ;;
esac

export PGHOST=/run/cp-pg PGDATABASE=contextplay PGUSER=contextplay PGCONNECT_TIMEOUT=5
PGPASSWORD=$(cat /run/secrets/app_password)
[ -n "$PGPASSWORD" ]
export PGPASSWORD
case "$1" in
    snapshot|restore)
        CONTEXTPLAY_BACKUP_KEY=$(cat /run/secrets/backup_key)
        export CONTEXTPLAY_BACKUP_KEY
        ;;
esac
case "$1" in
    checkpoint|restore)
        CONTEXTPLAY_DELETION_KEY=$(cat /run/secrets/deletion_key)
        export CONTEXTPLAY_DELETION_KEY
        ;;
esac
if [ "$1" = restore ]; then
    CONTEXTPLAY_SANDBOX_KEY=$(cat /run/secrets/CONTEXTPLAY_SANDBOX_KEY)
    export CONTEXTPLAY_SANDBOX_KEY
fi
exec "$python" "$tool" "$@" --objects /var/lib/contextplay/objects
