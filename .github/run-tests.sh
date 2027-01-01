#!/bin/sh
# Installs the module in a disposable Odoo 19 database and runs its tests. Needs Docker.
set -eu
name="revolut-ci-$$"
log=$(mktemp)
cleanup() { docker rm -f "$name-db" >/dev/null 2>&1 || true; docker network rm "$name" >/dev/null 2>&1 || true; rm -f "$log"; }
trap cleanup EXIT
docker network create "$name" >/dev/null
docker run -d --name "$name-db" --network "$name" --tmpfs /var/lib/postgresql/data \
  -e POSTGRES_USER=odoo -e POSTGRES_PASSWORD=odoo -e POSTGRES_DB=postgres postgres:16 >/dev/null
# The temporary server used during initialisation does not accept TCP connections.
tries=0
until docker exec "$name-db" pg_isready -q -h 127.0.0.1 -U odoo; do
  tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "PostgreSQL did not start" >&2; exit 1; }
  sleep 1
done
status=0
docker run --rm --network "$name" -e HOST="$name-db" -e USER=odoo -e PASSWORD=odoo \
  -v "$(pwd)/revolut_business:/mnt/extra-addons/revolut_business:ro" odoo:19.0 \
  odoo -d revolut_test -i revolut_business --test-tags /revolut_business --stop-after-init >"$log" 2>&1 || status=$?
cat "$log"
[ "$status" -eq 0 ] || exit "$status"
# A run that finds no tests must not pass.
grep -Eq ' 0 failed, 0 error\(s\) of [1-9][0-9]* tests' "$log"
