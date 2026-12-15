#!/bin/bash
# Create a project owner with no cluster-wide administrative capabilities.
set -euo pipefail

password=$(cat /run/secrets/app_password)
[[ "$password" =~ ^[a-f0-9]{64}$ ]] || exit 1
# Supply the password on standard input to avoid exposing it in process arguments.
psql -X --no-password --username "$POSTGRES_USER" --dbname postgres \
    --set ON_ERROR_STOP=on --host /run/cp-pg <<SQL
CREATE ROLE contextplay LOGIN NOSUPERUSER NOCREATEROLE NOCREATEDB NOREPLICATION NOBYPASSRLS PASSWORD '$password';
CREATE DATABASE contextplay OWNER contextplay;
REVOKE CONNECT, TEMPORARY ON DATABASE postgres, template1 FROM PUBLIC;
REVOKE ALL ON DATABASE contextplay FROM PUBLIC;
SQL
