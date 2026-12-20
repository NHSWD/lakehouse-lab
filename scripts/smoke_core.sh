#!/bin/sh
# Smoke test for the `core` profile (ADR-0003 s9 proofs 1 and 2). Needs the stack up (`make compose-up`). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-none}" # compose requires it; only `make compose-up` picks the mode (exec/ps never recreate)
dc() { docker compose -f "$F" --profile core "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }

for s in seaweedfs postgres polaris trino; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done
for s in polaris-bootstrap polaris-catalog-init; do
  code="$(docker inspect --format '{{.State.ExitCode}}' "$(dc ps -aq "$s")")"
  [ "$code" = 0 ] || fail "$s exit code $code"
  echo "ok: $s exited 0"
done

# buckets (created by catalog-init), checked from the host through the published S3 port with the generated key
set -a; . "$COMPOSE_ENV_FILES"; set +a
C="${POLARIS_CATALOG:?}"
LANDING="${S3_BUCKET_LANDING:?}"
WAREHOUSE="${S3_BUCKET_WAREHOUSE:?}"
s3="$(dc port seaweedfs "${CPORT_SEAWEEDFS_S3:?}")" || fail "S3 port is not published"
for b in "$LANDING" "$WAREHOUSE"; do
  code="$(curl -s -o /dev/null -w '%{http_code}' -I --user "$S3_ACCESS_KEY:$S3_SECRET_KEY" --aws-sigv4 aws:amz:${S3_REGION:?}:s3 "http://$s3/$b")"
  [ "$code" = 200 ] || fail "bucket $b: HTTP $code"
  echo "ok: bucket $b exists"
done

. "$ROOT/scripts/lib_trino.sh"
sch="smoke_$$"
trino "CREATE SCHEMA $C.$sch" >/dev/null || fail "CREATE SCHEMA"
trino "CREATE TABLE $C.$sch.t AS SELECT * FROM (VALUES (1, 2.5e0), (2, 3.5e0)) v(id, x)" >/dev/null || fail "CTAS"
res="$(trino "SELECT count(*), sum(x) FROM $C.$sch.t")"
[ "$res" = '"2","6.0"' ] || fail "SELECT returned $res"
echo "ok: Trino CREATE SCHEMA, CTAS and SELECT through Polaris: $res"
trino "DROP TABLE $C.$sch.t" >/dev/null || fail "DROP TABLE (purge)"
trino "DROP SCHEMA $C.$sch" >/dev/null || fail "DROP SCHEMA"
for ns in bronze silver gold; do
  trino "SHOW SCHEMAS FROM $C" | grep -qx "\"$ns\"" || fail "namespace $ns missing"
done
echo "ok: namespaces bronze, silver, gold; table dropped with purge"
echo "core smoke passed"
