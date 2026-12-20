#!/bin/sh
# Smoke test for the `bi` profile (ADR-0007, issue #179). Needs `make compose-up PROFILES=bi` (core is implied). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-none}" # compose requires it; only `make compose-up` picks the mode (exec/ps never recreate)
dc() { docker compose -f "$F" --profile core --profile bi "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }
set -a; . "$COMPOSE_ENV_FILES"; set +a

for s in cube superset; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done
code="$(docker inspect --format '{{.State.ExitCode}}' "$(dc ps -aq superset-init)")"
[ "$code" = 0 ] || fail "superset-init exit code $code"
echo "ok: superset-init exited 0"

# Superset from the host: health and a login as the local admin (provider db) that returns a token
curl -sf "http://localhost:${PORT_SUPERSET:?}/health" >/dev/null || fail "Superset /health on the host"
body="$(printf '{"username":"admin","password":"%s","provider":"db","refresh":false}' "${SUPERSET_ADMIN_PASSWORD:?}")"
res="$(curl -sf -H 'Content-Type: application/json' -d "$body" "http://localhost:$PORT_SUPERSET/api/v1/security/login")" || fail "Superset admin login"
case "$res" in *'"access_token"'*) echo "ok: Superset admin login returns a token";; *) fail "Superset login: no token";; esac

# Cube: REST on the host, SQL API only inside the Compose network
curl -sf "http://localhost:${PORT_CUBE_API:?}/readyz" >/dev/null || fail "Cube /readyz on the host"
echo "ok: Cube REST answers on port $PORT_CUBE_API"
if dc port cube "${CPORT_CUBE_SQL:?}" 2>/dev/null | grep -q .; then fail "the Cube SQL API (${CPORT_CUBE_SQL}) is published"; fi
echo "ok: Cube SQL API is not published"
psql_cube() { # <user> <password> <sql>
  dc exec -T -e PGPASSWORD="$2" postgres psql "host=cube port=$CPORT_CUBE_SQL user=$1 dbname=cube connect_timeout=10" -Atc "$3"
}
[ "$(psql_cube analyst "$CUBE_SQL_PASSWORD" 'SELECT 1' 2>&1 | tail -1)" = 1 ] || fail "Cube SQL API login as a persona"
echo "ok: Cube SQL API accepts a persona with the shared password"
if psql_cube mallory "$CUBE_SQL_PASSWORD" 'SELECT 1' >/dev/null 2>&1; then fail "Cube SQL API accepted an unknown user"; fi
if psql_cube analyst wrong-password 'SELECT 1' >/dev/null 2>&1; then fail "Cube SQL API accepted a wrong password"; fi
echo "ok: Cube SQL API rejects unknown users and wrong passwords"

# Cube to Trino through driverFactory (the path REST and SQL queries take); needs Trino with auth, so the governance profile
if dc exec -T trino cat /etc/trino/config.properties 2>/dev/null | grep -q 'authentication.type=oauth2'; then
  dc exec -T cube node -e '
    const config = require("/cube/conf/cube.js");
    const connect = async (securityContext) => (await config.driverFactory({ securityContext })).testConnection();
    (async () => {
      await connect({}); // start-up connection, no persona
      await connect({ user: "analyst" });
      const refused = await connect({ user: "mallory" }).then(() => "accepted", (e) => e.message);
      if (refused !== "unknown persona: mallory") throw new Error(`unknown persona was not refused: ${refused}`);
    })().catch((e) => { console.error(e.message); process.exit(1); });
  ' || fail "Cube to Trino connection or persona allow-list"
  echo "ok: Cube reaches Trino (no persona, analyst) and refuses an unknown persona"
  # agent token (G5, ADR-0008 s3): checkAuth with the two secrets, as the REST API calls it
  dc exec -T cube node -e '
    const jwt = require("jsonwebtoken");
    const { checkAuth } = require("/cube/conf/cube.js");
    const e = process.env, now = Math.floor(Date.now() / 1000);
    const agent = (user, claims = {}, secret = e.AI_AGENT_JWT_SECRET) =>
      jwt.sign({ user, agent: "ai-agent", iat: now, exp: now + 300, ...claims }, secret);
    const run = (t) => { const req = {}; try { checkAuth(req, t); return req.securityContext; } catch (err) { return err.message; } };
    const bad = [
      ["auditor", agent("auditor")], ["data_engineer", agent("data_engineer")], ["unknown persona", agent("mallory")],
      ["agent claim signed with the API secret", agent("analyst", {}, e.CUBEJS_API_SECRET)],
      ["expired", agent("analyst", { iat: now - 400, exp: now - 100 })], ["lives an hour", agent("analyst", { exp: now + 3600 })],
      ["wrong secret", agent("analyst", {}, "x")],
    ].filter(([, t]) => typeof run(t) !== "string").map(([n]) => n);
    if (bad.length) throw new Error(`accepted: ${bad}`);
    for (const p of ["analyst", "regional_analyst", "data_scientist", "business_user"]) {
      if (run(agent(p)).agent !== "ai-agent") throw new Error(`agent token for ${p} refused`);
    }
    if (run(jwt.sign({ user: "analyst" }, e.CUBEJS_API_SECRET)).user !== "analyst") throw new Error("plain REST token refused");
  ' || fail "Cube agent-token checks"
  echo "ok: Cube accepts agent tokens of the four personas and refuses auditor, engineer, forged, expired and long-lived ones"
  # the audit row of an agent query through the REST API (ADR-0008 s4): persona, svc-cube and ai-agent
  python3 "$ROOT/governance/check_agent_token.py" --env "$COMPOSE_ENV_FILES" || fail "agent token checks"
else
  echo "skip: Cube to Trino checks (Trino has no auth; add the governance profile)"
fi
echo "smoke-bi: all checks passed"
