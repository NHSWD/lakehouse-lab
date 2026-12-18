#!/usr/bin/env python3
"""M4 checks against a running stack (issue #183, docs/milestones/M4.md). Stdlib and `docker` only.

parity  every governed metric is the same through Cube's SQL API, its REST API and a direct Trino query on gold,
        per persona (business_user has no direct Trino login, so it is compared with data_engineer)
rest    a REST call with a persona token returns that persona's scope; unknown personas and missing tokens are refused
audit   Cube's queries for each persona are logged with principal svc-cube and the persona; with --audit-window these
        are only rows written while Superset ran, so the check shows that Superset's own queries are audited
grafana every panel of the four dashboards returns data (profile obs)
ram     the Grafana RAM panels are within 10% of `docker stats` (profile obs)

Needs the stack up with `etl`, `governance` and `bi` and the pipeline run. Prints `ok:` / `FAIL:` lines; exit 0 = every
check held. Usage: python -m tests.e2e.verify_m4 [--env PATH] [--only parity,rest,audit,grafana,ram] [--since-minutes N]
[--audit-window START,END (epoch seconds)]
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from governance.check_personas import statement, token
from scripts.gen_env import read_values

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
DASHBOARDS = ROOT / "deploy" / "compose" / "grafana" / "dashboards"
PEM = ROOT / "deploy" / "compose" / "trino" / "tls" / "trino.pem"
PERSONAS = ("data_engineer", "analyst", "regional_analyst", "data_scientist", "business_user")
PARTS = ("parity", "rest", "audit", "grafana", "ram")
# cube -> (governed measures, the same numbers written by hand on gold)
ITEMS = "lakehouse.gold.fct_order_items"
VIEWS = "lakehouse.gold.fct_page_views"
SOLD = "FILTER (WHERE status <> 'cancelled')"
METRICS = {
    "fct_order_items": (
        ("revenue", "orders", "aov", "units"),
        f"SELECT sum(line_amount) {SOLD}, count(DISTINCT order_id), "
        f"CAST(sum(line_amount) {SOLD} AS double) / count(DISTINCT order_id) {SOLD}, sum(quantity) {SOLD} FROM {ITEMS}",
    ),
    "fct_page_views": (("page_views", "sessions"), f"SELECT count(*), count(DISTINCT session_id) FROM {VIEWS}"),
    "funnel": (
        ("sessions", "conversion_orders", "conversion"),
        f"SELECT s, o, CAST(o AS double) / s FROM (SELECT (SELECT count(DISTINCT session_id) FROM {VIEWS}) AS s, "
        f"(SELECT count(DISTINCT order_id) {SOLD} FROM {ITEMS}) AS o)",
    ),
}
RELATIVE = 1e-6
RAM_TOLERANCE = 0.10
RAM_WINDOW = 35  # seconds; Prometheus scrapes every 15 s
# containers below this are reported but not judged: a few MiB of page cache move them by more than 10%
RAM_JUDGED_BYTES = 128 * 2**20
# empty when everything is healthy
EMPTY_PANELS = {"Asset checks that fail"}
failures: list[str] = []


def expect(label: str, ok: bool, detail: object = "") -> None:
    print(f"{'ok' if ok else 'FAIL'}: {label}" + ("" if ok else f" -> {detail}"), flush=True)
    if not ok:
        failures.append(label)


def same(values: list) -> bool:
    numbers = [float(v) for v in values]
    return all(abs(n - numbers[0]) <= RELATIVE * max(abs(numbers[0]), 1) for n in numbers)


def http(url: str, headers: dict | None = None, timeout: int = 60) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers or {}), timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        try:
            return e.code, json.loads(body)
        except ValueError:
            return e.code, {"error": body}


def jwt(secret: str, user: str, lifetime: int = 900) -> str:
    """A persona token for Cube's REST API: HS256, signed with CUBEJS_API_SECRET; `user` is the security context."""

    def part(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    header = part(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = part(json.dumps({"user": user, "exp": int(time.time()) + lifetime}).encode())
    signature = hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    return f"{header}.{payload}.{part(signature)}"


def rest(env: dict, cube: str, measures: tuple[str, ...], bearer: str | None) -> tuple[int, dict]:
    query = urllib.parse.urlencode({"query": json.dumps({"measures": [f"{cube}.{m}" for m in measures]})})
    url = f"http://localhost:{env['PORT_CUBE_API']}/cubejs-api/v1/load?{query}"
    deadline = time.monotonic() + 180
    while True:
        status, body = http(url, {"Authorization": bearer} if bearer else {})
        if body.get("error") != "Continue wait" or time.monotonic() > deadline:
            return status, body
        time.sleep(1)


def rest_values(env: dict, persona: str, cube: str) -> list:
    measures = METRICS[cube][0]
    status, body = rest(env, cube, measures, jwt(env["CUBE_API_SECRET"], persona))
    if status != 200 or "data" not in body:
        raise RuntimeError(f"REST {cube} as {persona}: HTTP {status} {str(body)[:300]}")
    return [body["data"][0][f"{cube}.{m}"] for m in measures]


def compose(*args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    argv = ["docker", "compose", "-f", str(COMPOSE)]
    argv += [a for p in ("core", "etl", "governance", "bi", "obs") for a in ("--profile", p)]
    run_env = os.environ | {"TRINO_AUTH": "oauth2"} | (env or {})
    return subprocess.run([*argv, *args], capture_output=True, text=True, timeout=600, check=False, env=run_env)


def sql_values(env: dict, persona: str, cube: str) -> list:
    """Through Cube's SQL API (not published), with psql in the postgres container."""
    select = ", ".join(f"MEASURE({m})" for m in METRICS[cube][0])
    target = f"host=cube port={env['CPORT_CUBE_SQL']} user={persona} dbname=cube connect_timeout=10"
    args = ["exec", "-T", "-e", "PGPASSWORD", "postgres", "psql", target, "-At", "-F", "|"]
    p = compose(*args, "-c", f"SELECT {select} FROM {cube}", env={"PGPASSWORD": env["CUBE_SQL_PASSWORD"]})
    if p.returncode != 0:
        raise RuntimeError(f"SQL API {cube} as {persona}: {p.stderr.strip()[-300:]}")
    return p.stdout.strip().splitlines()[-1].split("|")


def persona_token(env: dict, persona: str) -> str:
    form = {
        "grant_type": "password",
        "client_id": "lakehouse-cli",
        "username": persona,
        "password": env["KEYCLOAK_PERSONA_PASSWORD_" + persona.upper()],
    }
    return token(f"http://localhost:{env['PORT_KEYCLOAK']}", env["KEYCLOAK_REALM"], form)


def trino(env: dict, persona: str, sql: str) -> list:
    return statement(f"https://localhost:{env['PORT_TRINO_HTTPS']}", sql, persona_token(env, persona), cafile=str(PEM))


def parity(env: dict) -> None:
    for persona in PERSONAS:
        reader = "data_engineer" if persona == "business_user" else persona
        for cube, (measures, sql) in METRICS.items():
            label = f"parity {persona} {cube}"
            try:
                direct = trino(env, reader, sql)[0]
                over_sql = sql_values(env, persona, cube)
                over_rest = rest_values(env, persona, cube)
            except Exception as e:  # noqa: BLE001 - one failed metric must not hide the others
                expect(label, False, e)
                continue
            for i, measure in enumerate(measures):
                values = [direct[i], over_sql[i], over_rest[i]]
                ok = all(v not in (None, "") for v in values) and same(values) and float(values[0]) > 0
                expect(f"{label}.{measure}: Trino = SQL API = REST", ok, values)
                if ok:
                    print(f"note: {persona} {cube}.{measure} = {values[0]}")


def rest_scope(env: dict) -> None:
    revenue = {p: float(rest_values(env, p, "fct_order_items")[0]) for p in PERSONAS}
    full = revenue["data_engineer"]
    expect("REST: a regional_analyst token returns a filtered revenue", 0 < revenue["regional_analyst"] < full, revenue)
    others = [v for p, v in revenue.items() if p != "regional_analyst"]
    expect("REST: the other personas see the whole revenue", same(others), revenue)
    args = ("fct_order_items", ("revenue",))
    for persona in ("auditor", "mallory"):
        status, body = rest(env, *args, jwt(env["CUBE_API_SECRET"], persona))
        refused = "data" not in body and "unknown persona" in str(body.get("error"))
        expect(f"REST: a token for {persona} is refused", refused, (status, str(body)[:200]))
    for name, bearer in (("no token", None), ("a token with a wrong signature", jwt("wrong", "data_engineer"))):
        status, body = rest(env, *args, bearer)
        expect(f"REST: {name} is refused", status in (401, 403) and "data" not in body, (status, str(body)[:200]))


def audit_sql(since_minutes: int, window: tuple[int, int] | None = None) -> str:
    """Cube's finished queries on the sales facts; `window` (epoch seconds) keeps only rows written inside it."""
    when = (
        f"event_time BETWEEN from_unixtime({int(window[0])}) AND from_unixtime({int(window[1])})"
        if window
        else f"event_time > current_timestamp - INTERVAL '{int(since_minutes)}' MINUTE"
    )
    return (
        "SELECT DISTINCT user_name, principal, agent_account FROM lakehouse.audit.events "
        "WHERE event_type = 'query' AND principal = 'service-account-svc-cube' AND state = 'FINISHED' "
        f"AND strpos(query, 'fct_order_items') > 0 AND {when}"
    )


def audit(env: dict, since_minutes: int, window: tuple[int, int] | None = None) -> None:
    sql = audit_sql(since_minutes, window)
    where = "while Superset ran" if window else "recently"
    rows: list = []
    for _ in range(15):
        rows = trino(env, "auditor", sql)
        if {r[0] for r in rows} >= set(PERSONAS):
            break
        time.sleep(2)
    for persona in PERSONAS:
        found = [r for r in rows if r[0] == persona]
        ok = bool(found) and all(r[1] == r[2] == "service-account-svc-cube" for r in found)
        expect(f"audit: Cube's query for {persona} {where} names the persona and svc-cube", ok, found or "no row")


def grafana_get(env: dict, path: str, params: dict) -> dict:
    basic = base64.b64encode(f"admin:{env['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
    url = f"http://localhost:{env['PORT_GRAFANA']}{path}?{urllib.parse.urlencode(params)}"
    status, body = http(url, {"Authorization": f"Basic {basic}"})
    if status != 200:
        raise RuntimeError(f"Grafana {path}: HTTP {status} {str(body)[:200]}")
    return body


def prom(env: dict, expr: str) -> list[dict]:
    """An instant query through Grafana's datasource proxy, so the numbers are the ones a panel gets."""
    expr = expr.replace("$__rate_interval", "2m").replace("$__interval", "1m")
    return grafana_get(env, "/api/datasources/proxy/uid/prometheus/api/v1/query", {"query": expr})["data"]["result"]


def dashboard_panels(uid: str, env: dict) -> list[dict]:
    panels = grafana_get(env, f"/api/dashboards/uid/{uid}", {})["dashboard"]["panels"]
    return [p for panel in panels for p in (panel.get("panels") or [panel]) if p.get("targets")]


def grafana(env: dict) -> None:
    for uid in sorted(p.stem for p in DASHBOARDS.glob("*.json")):
        uid = json.loads((DASHBOARDS / f"{uid}.json").read_text())["uid"]
        panels = dashboard_panels(uid, env)
        empty = []
        for panel in panels:
            if panel["title"] not in EMPTY_PANELS and not any(prom(env, t["expr"]) for t in panel["targets"]):
                empty.append(panel["title"])
        expect(f"grafana: every panel of {uid} has data", bool(panels) and not empty, f"no data: {empty}")


def docker_stats() -> dict[str, int]:
    """compose service -> bytes in use, for the running containers of the project."""
    units = {"B": 1, "KiB": 2**10, "MiB": 2**20, "GiB": 2**30}
    ps = compose("ps", "--format", "json")
    names = {c["Name"]: c["Service"] for c in map(json.loads, filter(str.strip, ps.stdout.splitlines()))}
    argv = ["docker", "stats", "--no-stream", "--format", "{{json .}}", *names]
    out = subprocess.run(argv, capture_output=True, text=True, timeout=60, check=True).stdout
    used = {}
    for row in map(json.loads, out.splitlines()):
        value = row["MemUsage"].split("/")[0].strip()
        number = value.rstrip("BKMGi")
        used[names[row["Name"]]] = int(float(number) * units[value[len(number) :]])
    return used


def deviation(shown: float, samples: list[float]) -> float:
    """How far `shown` is outside the range of the `docker stats` samples taken around it, as a fraction."""
    low, high = min(samples), max(samples)
    if low <= shown <= high:
        return 0.0
    nearest = low if shown < low else high
    return abs(shown - nearest) / nearest


def ram(env: dict) -> None:
    panels = {p["id"]: p for p in dashboard_panels("containers", env)}
    per_service, total = panels[3]["targets"][0]["expr"], panels[1]["targets"][0]["expr"]
    # the panel's value is the last scrape, so `docker stats` is sampled over more than two scrape intervals before it
    deadline = time.monotonic() + RAM_WINDOW
    samples = [docker_stats()]
    while time.monotonic() < deadline:
        samples.append(docker_stats())
    shown = {
        r["metric"]["container_label_com_docker_compose_service"]: float(r["value"][1]) for r in prom(env, per_service)
    }
    shown_total = float(prom(env, total)[0]["value"][1])
    samples.append(docker_stats())
    last = samples[-1]
    print("| service | Grafana MiB | docker stats MiB | deviation |")
    off = []
    for service in sorted(set.intersection(*(set(s) for s in samples))):
        value = shown.get(service)
        if value is None:
            off.append(f"{service}: not in the panel")
            continue
        d = deviation(value, [s[service] for s in samples])
        print(f"| {service} | {value / 2**20:.0f} | {last[service] / 2**20:.0f} | {d:.1%} |")
        if d > RAM_TOLERANCE and last[service] >= RAM_JUDGED_BYTES:
            off.append(f"{service}: {d:.1%}")
    d = deviation(shown_total, [sum(s.values()) for s in samples])
    print(f"| total | {shown_total / 2**20:.0f} | {sum(last.values()) / 2**20:.0f} | {d:.1%} |")
    expect("ram: the Grafana total is within 10% of docker stats", d <= RAM_TOLERANCE, f"{d:.1%}")
    expect("ram: every service of 128 MiB or more is within 10% of docker stats", not off, off)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    ap.add_argument("--only", default=",".join(PARTS), help="comma-separated parts")
    ap.add_argument("--since-minutes", type=int, default=60, help="audit window")
    ap.add_argument("--audit-window", help="START,END in epoch seconds: audit rows must fall inside (the Superset run)")
    args = ap.parse_args(argv)
    wanted = args.only.split(",")
    window = tuple(map(int, args.audit_window.split(","))) if args.audit_window else None
    if window and len(window) != 2:
        ap.error("--audit-window needs START,END")
    if unknown := set(wanted) - set(PARTS):
        ap.error(f"unknown parts: {sorted(unknown)}")
    env = read_values(Path(args.env).read_text())
    os.environ.setdefault("COMPOSE_ENV_FILES", args.env)
    failures.clear()
    checks = {
        "parity": lambda: parity(env),
        "rest": lambda: rest_scope(env),
        "audit": lambda: audit(env, args.since_minutes, window),
        "grafana": lambda: grafana(env),
        "ram": lambda: ram(env),
    }
    for part in wanted:
        try:
            checks[part]()
        except Exception as e:  # noqa: BLE001 - report it and run the remaining parts
            expect(f"{part}: ran to the end", False, repr(e))
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
