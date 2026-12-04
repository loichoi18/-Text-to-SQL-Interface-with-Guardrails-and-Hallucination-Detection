#!/bin/sh
# Docker init hook: create the SELECT-only role with the password from
# $READONLY_PASSWORD instead of a value hardcoded in the repo.
set -eu
psql -v ON_ERROR_STOP=1 \
     -v readonly_password="${READONLY_PASSWORD:?READONLY_PASSWORD must be set}" \
     --username "$POSTGRES_USER" --dbname "$POSTGRES_DB" \
     -f /seed/03_readonly_user.sql
