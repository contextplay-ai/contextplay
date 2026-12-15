#!/bin/sh
# Translate individually mounted Compose files into the application's environment contract.
set -eu
umask 077

if [ "$#" -ne 1 ]; then
    exit 2
fi
case "$1" in
    serve|worker|collect) ;;
    *) exit 2 ;;
esac

for variable in CONTEXTPLAY_SIGNING_KEY CONTEXTPLAY_SANDBOX_KEY CONTEXTPLAY_AUTHOR_TOKEN \
    CONTEXTPLAY_REVIEWER_TOKEN CONTEXTPLAY_PUBLISHER_TOKEN CONTEXTPLAY_OPERATOR_TOKEN \
    CONTEXTPLAY_RUNTIME_TOKEN CONTEXTPLAY_WORKER_PUBLIC_KEY
do
    value=$(cat "/run/secrets/$variable")
    [ -n "$value" ]
    export "$variable=$value"
done

password=$(cat /run/secrets/app_password)
case "$password" in
    ""|*[!a-f0-9]*) exit 1 ;;
esac
[ "${#password}" -eq 64 ]
export CONTEXTPLAY_DB_URL="host=/run/cp-pg dbname=contextplay user=contextplay password=$password sslmode=disable connect_timeout=5"
/opt/contextplay/.venv/bin/python /opt/contextplay/check-build.py
if [ "$1" = collect ]; then
    exec /usr/local/bin/contextplay collect --team /run/contextplay/team.yaml --listen 0.0.0.0:8417
fi
exec /usr/local/bin/contextplay "$1" --team /run/contextplay/team.yaml
