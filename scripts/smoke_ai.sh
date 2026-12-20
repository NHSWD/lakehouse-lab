#!/bin/sh
# Smoke test for the `ai` profile (ADR-0008, issue #209). Needs `make compose-up PROFILES=ai` (core is implied). Exit 0 = pass.
# Ollama runs on the host and is checked last: SMOKE_AI_OLLAMA=skip skips it (CI has no model).
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-none}" BI_SSO="${BI_SSO:-false}" # compose requires them; only `make compose-up` picks the mode
dc() { docker compose -f "$F" --profile core --profile ai "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }
set -a; . "$COMPOSE_ENV_FILES"; set +a

for s in postgres chat; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done
code="$(docker inspect --format '{{.State.ExitCode}}' "$(dc ps -aq rag-index)")"
[ "$code" = 0 ] || fail "rag-index exit code $code"
echo "ok: rag-index exited 0"

curl -sf "http://127.0.0.1:${PORT_CHAT:?}/_stcore/health" >/dev/null || fail "chat health on the host (port $PORT_CHAT)"
echo "ok: chat answers on 127.0.0.1:$PORT_CHAT"
case "$(dc port chat "${CPORT_CHAT:?}")" in 127.0.0.1:*) echo "ok: chat is bound to 127.0.0.1";; *) fail "chat is not bound to 127.0.0.1";; esac

v="$(dc exec -T postgres psql -U postgres -d rag -Atc "SELECT extversion FROM pg_extension WHERE extname='vector'")"
[ "$v" = 0.8.7 ] || fail "pgvector version '$v' (want 0.8.7)"
echo "ok: pgvector $v in the core Postgres (database rag)"
n="$(dc exec -T postgres psql -U postgres -d polaris -Atc "SELECT count(*) FROM pg_database")"
[ "${n:-0}" -ge 3 ] || fail "core databases missing after the image change"
echo "ok: existing databases still present"

if [ "${SMOKE_AI_OLLAMA:-}" = skip ]; then
  echo "skip: Ollama (SMOKE_AI_OLLAMA=skip)"
else
  tags="$(curl -sf "http://127.0.0.1:11434/api/tags")" || fail "Ollama does not answer on 127.0.0.1:11434 (start it: ollama serve)"
  for m in "${OLLAMA_CHAT_MODEL:?}" "${OLLAMA_EMBED_MODEL:?}"; do
    case "$tags" in *"\"$m"*) echo "ok: Ollama model $m pulled";; *) fail "Ollama model $m not pulled (ollama pull $m)";; esac
  done
fi
echo "smoke-ai: all checks passed"
