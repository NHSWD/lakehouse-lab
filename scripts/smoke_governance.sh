#!/bin/sh
# Smoke test for the `governance` profile (ADR-0006, issue #145). Needs `make up PROFILES=etl,governance` (core is implied;
# the Dagster and Jupyter proxy checks need etl). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
dc() { docker compose -f "$F" --profile core --profile etl --profile governance "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }
set -a; . "$COMPOSE_ENV_FILES"; set +a

for s in keycloak opensearch openmetadata-server oauth2-proxy-dagster oauth2-proxy-jupyter trino; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done
code="$(docker inspect --format '{{.State.ExitCode}}' "$(dc ps -aq openmetadata-migrate)")"
[ "$code" = 0 ] || fail "openmetadata-migrate exit code $code"
echo "ok: openmetadata-migrate exited 0"

# Keycloak: the realm is imported and its issuer is the browser-facing address, seen from the host and from a container
realm="${KEYCLOAK_REALM:?}"
issuer="http://localhost:${PORT_KEYCLOAK:?}/realms/$realm"
disc="$(curl -sf "$issuer/.well-known/openid-configuration")" || fail "realm $realm: no discovery document on the host"
case "$disc" in *"\"issuer\":\"$issuer\""*) echo "ok: issuer $issuer (host)";; *) fail "host issuer differs from $issuer";; esac
inner="$(dc exec -T oauth2-proxy-dagster wget -q -O - "http://keycloak:${CPORT_KEYCLOAK:?}/realms/$realm/.well-known/openid-configuration")" \
  || fail "container cannot reach Keycloak at keycloak:$CPORT_KEYCLOAK"
case "$inner" in *"\"issuer\":\"$issuer\""*) echo "ok: same issuer from the Compose network (token and JWKS at keycloak:$CPORT_KEYCLOAK)";; *) fail "container issuer differs";; esac
jwks="$(curl -sf "http://localhost:${PORT_KEYCLOAK}/realms/$realm/protocol/openid-connect/certs")" && case "$jwks" in *'"keys"'*) ;; *) fail "no JWKS";; esac

# oauth2-proxy: an unauthenticated browser request is sent to the Keycloak login (302 to the host-facing issuer)
for pair in "dagster:${PORT_OAUTH2_PROXY_DAGSTER:?}" "jupyter:${PORT_OAUTH2_PROXY_JUPYTER:?}"; do
  name="${pair%%:*}"; port="${pair##*:}"
  hdr="$(curl -s -o /dev/null -D - "http://localhost:$port/")"
  case "$hdr" in *" 302"*) ;; *" 403"*) ;; *) fail "proxy $name: expected a redirect to the login, got: $(echo "$hdr" | head -1)";; esac
  loc="$(printf '%s' "$hdr" | tr -d '\r' | sed -n 's/^[Ll]ocation: //p')"
  case "$loc" in *"/oauth2/start"*|"$issuer/protocol/openid-connect/auth"*) ;; *) fail "proxy $name: bad Location $loc";; esac
  # follow to the Keycloak login redirect
  start="$(curl -s -o /dev/null -D - "http://localhost:$port/oauth2/start?rd=/")"
  loc2="$(printf '%s' "$start" | tr -d '\r' | sed -n 's/^[Ll]ocation: //p')"
  case "$loc2" in "$issuer/protocol/openid-connect/auth"*"client_id=oauth2-proxy-$name"*) ;; *) fail "proxy $name: login redirect is $loc2";; esac
  page="$(curl -s -o /dev/null -w '%{http_code}' "$loc2")"
  [ "$page" = 200 ] || fail "proxy $name: Keycloak login page HTTP $page"
  echo "ok: SSO proxy $name (port $port) redirects to the Keycloak login (page 200)"
done

# OpenMetadata
v="$(curl -sf "http://localhost:${PORT_OPENMETADATA:?}/api/v1/system/version")" || fail "OpenMetadata API"
echo "ok: OpenMetadata API answers: $v"

# Trino: TLS with the generated certificate (verified, not -k) and the unchanged plain HTTP path that existing clients use
pem="$ROOT/deploy/compose/trino/tls/trino.pem"
info="$(curl -sf --cacert "$pem" "https://localhost:${PORT_TRINO_HTTPS:?}/v1/info")" || fail "Trino HTTPS with the generated certificate"
case "$info" in *'"starting":false'*) echo "ok: Trino HTTPS (verified certificate for localhost)";; *) fail "Trino HTTPS info: $info";; esac
curl -sf "http://localhost:${PORT_TRINO:?}/v1/info" >/dev/null || fail "Trino plain HTTP port"
res="$(dc exec -T trino trino --execute "SELECT count(*) FROM ${POLARIS_CATALOG:?}.information_schema.schemata")" || fail "Trino query"
echo "ok: existing Trino clients still work (HTTP $PORT_TRINO, in-network $TRINO_HOST:$TRINO_PORT): $res schemas"
dc exec -T dagster-daemon python -c "
import os, trino
c = trino.dbapi.connect(host=os.environ['TRINO_HOST'], port=int(os.environ['TRINO_PORT']), user='smoke').cursor()
c.execute('SELECT 1'); assert c.fetchall() == [[1]]" || fail "Dagster-side Trino client"
echo "ok: Python Trino client from the Dagster container"
echo "governance smoke passed"
