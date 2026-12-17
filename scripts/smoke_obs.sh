#!/bin/sh
# Smoke test for the `obs` profile (ADR-0007, issue #179). Needs `make up PROFILES=obs` (core is implied). Exit 0 = pass.
set -eu
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
F="$ROOT/deploy/compose/docker-compose.yml"
COMPOSE_ENV_FILES="${COMPOSE_ENV_FILES:-$ROOT/.env}"
export COMPOSE_ENV_FILES
export TRINO_AUTH="${TRINO_AUTH:-none}" # compose requires it; only `make up` picks the mode (exec/ps never recreate)
dc() { docker compose -f "$F" --profile core --profile obs "$@"; }
fail() { echo "FAIL: $*" >&2; dc ps -a >&2 || true; exit 1; }
set -a; . "$COMPOSE_ENV_FILES"; set +a

for s in prometheus grafana cadvisor postgres-exporter dagster-exporter; do
  st="$(dc ps --format '{{.Health}}' "$s")"
  [ "$st" = healthy ] || fail "$s is not healthy ($st)"
  echo "ok: $s healthy"
done
for s in cadvisor postgres-exporter dagster-exporter; do
  case "$(dc ps --format '{{.Ports}}' "$s")" in *"->"*) fail "$s publishes a host port";; esac
done
echo "ok: the exporters publish no host port"

prom="http://localhost:${PORT_PROMETHEUS:?}"
query() { curl -sf -G --data-urlencode "query=$1" "$prom/api/v1/query"; }
# every scrape job of prometheus.yml is up (the first scrape can take one interval)
i=0
while :; do
  down="$(curl -sf "$prom/api/v1/targets?state=active" | tr '{' '\n' | grep -c '"health":"down"\|"health":"unknown"' || true)"
  [ "$down" = 0 ] && break
  i=$((i + 1)); [ "$i" -le 12 ] || fail "$down Prometheus targets are not up"
  sleep 5
done
jobs="prometheus cadvisor postgres polaris seaweedfs dagster-exporter"
# the trino job exists only when the stack was started with the governance profile (svc-prom token)
[ "$(dc exec -T prometheus printenv BI_SSO)" != true ] || jobs="$jobs trino"
for job in $jobs; do
  query "up{job=\"$job\"} == 1" | grep -q '"value"' || fail "Prometheus job $job is not up"
done
echo "ok: all Prometheus scrape jobs are up"

# cAdvisor reports per-container memory with the compose limit (Docker Desktop needs the privileged flag set, research 0005 s4)
r="$(query 'container_memory_working_set_bytes{name=~".*-postgres-1"}')" || fail "Prometheus query"
case "$r" in *'"value"'*) echo "ok: cAdvisor reports the working set of the postgres container";; *) fail "no per-container series from cAdvisor";; esac
r="$(query 'pg_up == 1')" || fail "Prometheus query"
case "$r" in *'"value"'*) echo "ok: postgres_exporter reports pg_up=1";; *) fail "pg_up is not 1";; esac

# Grafana: healthy database, the provisioned datasource answers a query through the Grafana proxy
g="http://localhost:${PORT_GRAFANA:?}"
curl -sf "$g/api/health" | grep -q '"database": *"ok"' || fail "Grafana /api/health"
auth="admin:${GRAFANA_ADMIN_PASSWORD:?}"
curl -sf -u "$auth" "$g/api/datasources/uid/prometheus" | grep -q '"type":"prometheus"' || fail "Grafana has no provisioned Prometheus datasource"
curl -sf -u "$auth" "$g/api/datasources/proxy/uid/prometheus/api/v1/query?query=up" | grep -q '"status":"success"' || fail "Grafana to Prometheus query"
echo "ok: Grafana answers and queries Prometheus through its datasource"
for d in containers query-engines dagster-health storage-catalog; do
  curl -sf -u "$auth" "$g/api/dashboards/uid/$d" >/dev/null || fail "Grafana dashboard $d is not provisioned"
done
echo "ok: the four Grafana dashboards are provisioned"
echo "smoke-obs: all checks passed"
