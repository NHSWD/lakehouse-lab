"""`make demo-m3`: the M3 governance demo on minikube (`etl` + `governance`), judged against the M3 criteria.

1. run the M2 pipeline through Dagster for the history and two simulated days, now with Trino behind Keycloak and
   TLS, and reconcile every source (the same checks as `make demo-m2`: every client works through its service account)
2. log in as each persona and run the same Trino queries (governance/check_personas.py): full, masked, row-filtered,
   hashed and denied results, `ai-agent` running as `analyst`, a Polaris denial
3. the Dagster and JupyterLab proxies redirect to the Keycloak login
4. the audit log holds those queries with the persona's identity (governance/check_audit.py)
5. `make metadata-ingest`, then the PII tags and the landing-to-gold lineage in OpenMetadata
6. break a gold contract and a silver test in a copy of the dbt project: the build stops (tests/e2e/verify_m3.py)
7. report: `kubectl top` against ADR-0002 (reported, never a failure), written to stdout and build/m3-demo-report.md

Needs `make up PROFILES=etl,governance` (the Makefile target runs it) and LAKEHOUSE_ENV_FILE at .env; the port
forwards are opened for the length of the run. Stdlib only on the host.
Exit 0 = every check passed, 1 = a check or a run failed.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path

from ingestion import clickstream as clicks
from ingestion import orders as gen
from scripts import budget, gen_env
from tests.e2e import demo_m2, stack
from tests.e2e.demo_m2 import Check, DemoError

ROOT = Path(__file__).resolve().parents[2]
VERIFY = ROOT / "tests" / "e2e" / "verify_m3.py"
REPORT = ROOT / "build" / "m3-demo-report.md"
PROFILES = ["core", "etl", "governance"]
K8S_PY = ROOT / "scripts" / "k8s.py"
INGEST = ROOT / "governance" / "ingest.py"
# criterion -> a line printed by `governance/ingest.py --verify`
METADATA_CRITERIA = (
    ("OpenMetadata: PII tags on silver.customers", "pii classification on silver.customers"),
    ("OpenMetadata: lineage landing -> gold", "lineage landing -> bronze -> silver -> gold"),
)
LINE = re.compile(r"^(ok|FAIL): (.*)$")
# M3 acceptance criteria -> a line printed by the governance check scripts (an `ok:` line containing the text)
PERSONA_CRITERIA = (
    ("data_engineer sees full, raw PII", "data_engineer sees raw PII"),
    ("analyst sees masked PII and every row", "analyst sees masked PII"),
    ("regional_analyst sees masked PII and only its rows", "regional_analyst sees only its region's rows"),
    ("data_scientist sees hashed PII on gold", "data_scientist sees hashed PII on gold"),
    ("data_scientist is denied silver", "data_scientist is denied silver"),
    ("auditor is denied business data", "auditor is denied"),
    ("ai-agent as analyst sees masked PII", "ai-agent as analyst sees masked PII"),
    ("Polaris denies a direct table load outside the grants", "Polaris: data_scientist is denied a silver table load"),
)
AUDIT_CRITERIA = (
    ("audit: each persona's query is logged with its identity", "'s query is audited with its own identity"),
    ("audit: the agent's row names both identities", "records both identities"),
    ("audit: masked and filtered reads are flagged", "regional_analyst's query is flagged masked and filtered"),
    ("audit: only the auditor reads the log", "data_engineer cannot read"),
    ("audit: Keycloak logins are logged", "Keycloak: the persona logins are in the log"),
)
TOLERANCE = demo_m2.TOLERANCE
SCRIPT_TIMEOUT = 900


def parse_lines(output: str) -> list[tuple[str, bool]]:
    """`ok: label` / `FAIL: label -> detail` lines of governance/check_*.py -> (label, passed)."""
    found = (LINE.match(line) for line in output.splitlines())
    return [(m.group(2), m.group(1) == "ok") for m in found if m]


def criteria(prefix: str, lines: list[tuple[str, bool]], wanted: tuple[tuple[str, str], ...]) -> list[Check]:
    """One check per acceptance criterion: some `ok:` line contains the text and no line containing it failed."""
    checks: list[Check] = []
    for name, needle in wanted:
        hits = [ok for label, ok in lines if needle in label]
        checks.append((f"{prefix}{name}", bool(hits) and all(hits), f"{len(hits)} line(s)" if hits else "not reported"))
    return checks


def script_checks(label: str, code: int, lines: list[tuple[str, bool]], output: str) -> Check:
    bad = [name for name, ok in lines if not ok]
    detail = f"{len(lines)} expectations held" if code == 0 and lines else f"failed: {bad or output.strip()[-300:]}"
    return (f"{label}: every expectation held", code == 0 and bool(lines) and not bad, detail)


def run_script(args: list[str]) -> tuple[int, str]:
    env = os.environ | {"PYTHONPATH": str(ROOT)}
    p = subprocess.run(args, capture_output=True, text=True, timeout=SCRIPT_TIMEOUT, check=False, env=env, cwd=ROOT)
    return p.returncode, p.stdout + p.stderr


def sso_check(name: str, status: int, location: str, login_status: int, issuer: str) -> Check:
    """An unauthenticated request to a proxy is sent on to the Keycloak login of that proxy's client."""
    auth = f"{issuer}/protocol/openid-connect/auth"
    ok = status in (302, 403) and location.startswith(auth) and f"client_id=oauth2-proxy-{name}" in location
    ok = ok and login_status == 200
    return (f"SSO: {name} asks for a Keycloak login", ok, f"HTTP {status}, login page {login_status}")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def fetch_status(url: str) -> tuple[int, str]:
    """Status and Location of one request, redirects not followed."""
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(url, timeout=30) as r:
            return r.status, r.headers.get("Location", "")
    except urllib.error.HTTPError as e:
        return e.code, e.headers.get("Location", "")


def sso(env: dict[str, str]) -> list[Check]:
    issuer = f"http://localhost:{env['PORT_KEYCLOAK']}/realms/{env['KEYCLOAK_REALM']}"
    checks = []
    for name in ("dagster", "jupyter"):
        base = f"http://localhost:{env['PORT_OAUTH2_PROXY_' + name.upper()]}"
        status, _ = fetch_status(base + "/")
        _, location = fetch_status(base + "/oauth2/start?rd=/")
        login = fetch_status(location)[0] if location.startswith("http") else 0
        checks.append(sso_check(name, status, location, login, issuer))
    return checks


def metadata_checks(wanted: tuple[tuple[str, str], ...] = METADATA_CRITERIA) -> list[Check]:
    """`make metadata-ingest`, then `ingest.py --verify` in the audit-writer pod, which reaches OpenMetadata."""
    code, out = run_script([sys.executable, str(K8S_PY), "metadata-ingest"])
    print(out, flush=True)
    if code:
        return [("OpenMetadata: metadata ingestion", False, (out.strip().splitlines() or ["no output"])[-1])]
    args = ("audit-writer", "python", "-", "--verify")
    # the audit-writer pod does not hold the OpenMetadata admin's secret: pass it on stdin
    name = "KEYCLOAK_SVC_OM_INGEST_SECRET"
    secret = {name: gen_env.read_values(demo_m2.env_path().read_text()).get(name, "")}
    p = demo_m2.on_stack("exec", *args, stdin=INGEST.read_text(), env=secret, timeout=600)
    out = p.stdout + p.stderr
    print(out, flush=True)
    lines = parse_lines(out)
    return [script_checks("metadata", p.returncode, lines, out), *criteria("", lines, wanted)]


def gate_checks(res: dict) -> list[Check]:
    """A broken contract fails its model before it writes; a failing test makes dbt skip what reads the model."""
    c, g = res["contract"], res["gate"]
    model = c["statuses"].get("daily_revenue")
    contract_msg = c["messages"].get("daily_revenue", "") + c["tail"]
    failing = [n for n, s in g["statuses"].items() if s == "fail"]
    skipped = {n for n, s in g["statuses"].items() if s == "skipped"}
    stopped = {"daily_revenue", "orders_by_status"} <= skipped and g["statuses"].get("orders") == "success"
    return [
        (
            "gate: a broken gold contract fails the build",
            c["exit"] != 0 and model == "error" and "contract" in contract_msg.lower(),
            f"daily_revenue {model}, exit {c['exit']}",
        ),
        (
            "gate: the contract failure left the gold table untouched",
            c["rows_before"] == c["rows_after"] > 0,
            f"{c['rows_before']} rows before, {c['rows_after']} after",
        ),
        (
            "gate: a failing silver test stops the gold models downstream",
            g["exit"] != 0 and bool(failing) and stopped,
            f"failed {failing[:2]}, {len(skipped)} nodes skipped, daily_revenue {g['statuses'].get('daily_revenue')}",
        ),
    ]


def memory_report(peak: dict[str, int], after: dict[str, int], rendered: budget.Report) -> list[str]:
    def mib(b: int) -> str:
        return f"{b / 2**20:.0f}"

    lines = ["| service | profile | after run MiB | peak MiB | limit MiB |", "|---|---|---|---|---|"]
    for svc, (profile, limit, _) in sorted(rendered.per_service.items(), key=lambda i: (i[1][0], i[0])):
        if svc in after:  # one-shot jobs have exited
            lines.append(f"| {svc} | {profile} | {mib(after[svc])} | {mib(peak.get(svc, 0))} | {mib(limit)} |")
    lines += ["", "| profile | peak GiB | limit sum GiB | ADR-0002 budget GiB | verdict |", "|---|---|---|---|---|"]
    peaks = 0.0
    for profile in rendered.profiles:
        used = sum(b for s, b in peak.items() if s in rendered.per_service and rendered.per_service[s][0] == profile)
        limits = rendered.per_profile[profile]
        cap = rendered.table.profiles[profile]
        peaks += used / budget.GIB
        verdict = "OVER by more than 15%: amend ADR-0002" if used / budget.GIB > cap * (1 + TOLERANCE) else "within"
        lines.append(f"| {profile} | {used / budget.GIB:.2f} | {limits / budget.GIB:.2f} | {cap:g} | {verdict} |")
    lines += [
        "",
        f"Sum of memory limits {rendered.total / budget.GIB:.2f} GiB of {rendered.limit_bytes / budget.GIB:g} GiB "
        "of quota; "
        f"sum of the profile peaks {peaks:.2f} GiB (peaks of different services need not coincide).",
    ]
    return lines


class Watcher:
    """Samples memory every 3 s on a thread, keeping the peak per service (a shorter peak can be missed)."""

    def __init__(self, ids: dict[str, str]):
        self.ids, self.peak = ids, {}
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self.loop, daemon=True)

    def loop(self) -> None:
        while not self.stop.wait(3):
            try:
                for svc, used in demo_m2.sample(self.ids).items():
                    self.peak[svc] = max(used, self.peak.get(svc, 0))
            except DemoError:
                pass

    def __enter__(self) -> Watcher:
        self.thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop.set()
        self.thread.join()


def render(orders: int, runs: list[tuple[str, tuple[str, float]]], checks: list[Check], memory: list[str]) -> str:
    lines = [f"# M3 demo report ({orders} orders)", ""]
    lines += [f"- {label}: Dagster run `{run_id}`, {seconds:.0f}s" for label, (run_id, seconds) in runs]
    lines += ["", "## Checks", "", "| result | check | detail |", "|---|---|---|"]
    lines += [f"| {demo_m2.result(ok)} | {name} | {detail} |" for name, ok, detail in checks]
    lines += ["", "## Memory (`kubectl top`) vs ADR-0002", "", *memory, ""]
    return "\n".join(lines)


def verify(*args: str) -> dict:
    """Run verify_m3.py in the code-location container and parse its one JSON line."""
    out = demo_m2.execute("dagster-daemon", "python", "-", *args, stdin=VERIFY.read_text(), timeout=1800)
    return json.loads(out.splitlines()[-1])


def demo(orders: int, days: int, events: int) -> int:
    env_file = demo_m2.env_path()
    env = gen_env.read_values(env_file.read_text())
    default = gen_env.load_ports(ROOT / "deploy" / "ports.toml")["CPORT_DAGSTER"]
    cport = env.get("CPORT_DAGSTER") or default
    url = f"http://{demo_m2.on_stack('address', 'dagster-webserver', cport)}/graphql"
    ps = demo_m2.on_stack("ps")
    ids = {c["Name"]: c["Service"] for c in ps}
    rendered = demo_m2.cluster_budget(PROFILES)
    unhealthy = sorted(c["Service"] for c in ps if c.get("Health") not in ("healthy", ""))
    checks: list[Check] = [
        (
            "every running service is healthy",
            not unhealthy,
            f"unhealthy: {unhealthy}" if unhealthy else f"{len(ps)} services",
        ),
        (
            "budget guard: memory limits of core+etl+governance within the cap (ADR-0002)",
            rendered.ok,
            f"{rendered.total / budget.GIB:.2f} of {rendered.limit_bytes / budget.GIB:.0f} GiB",
        ),
    ]

    runs: list[tuple[str, tuple[str, float]]] = []
    with Watcher(ids) as watch:
        earlier = demo_m2.clickstream_rows()
        for day in range(days + 1):
            if day in (0, days):  # the second delivery of the same events is the at-least-once case
                demo_m2.produce(events)
                print(f"day {day}: {events} clickstream events produced", flush=True)
            run_id, seconds, _ = demo_m2.run_job(url, demo_m2.JOB, demo_m2.day_config(orders, day), ids, f"day {day}")
            runs.append((f"day {day}" if day else "history (day 0)", (run_id, seconds)))
        deliveries = 1 if days == 0 else 2

        query = """{ assetNodes { assetKey { path } dependencyKeys { path }
          assetMaterializations(limit: 1) { runId }
          assetChecksOrError { ... on AssetChecks { checks { name
            executionForLatestMaterialization { runId status } } } } } }"""
        checks += demo_m2.dagster_checks(demo_m2.graphql(url, query)["assetNodes"], runs[-1][1][0])
        measured = demo_m2.measure(days, events, deliveries, earlier)
        checks += demo_m2.reconcile(measured)
        checks += demo_m2.run_notebooks()

        arg = ["--env", str(env_file)]
        code, out = run_script([sys.executable, str(ROOT / "governance" / "check_personas.py"), *arg])
        print(out, flush=True)
        lines = parse_lines(out)
        checks += [script_checks("personas", code, lines, out), *criteria("", lines, PERSONA_CRITERIA)]
        checks += sso(env)
        code, out = run_script([sys.executable, str(ROOT / "governance" / "check_audit.py"), *arg])
        print(out, flush=True)
        lines = parse_lines(out)
        checks += [script_checks("audit log", code, lines, out), *criteria("", lines, AUDIT_CRITERIA)]

        checks += metadata_checks()
        checks += gate_checks(verify("gate"))

    after = demo_m2.sample(ids)
    peak = {s: max(after.get(s, 0), watch.peak.get(s, 0)) for s in after.keys() | watch.peak.keys()}
    text = render(orders, runs, checks, memory_report(peak, after, rendered))
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    failed = demo_m2.failures(checks)
    if failed:
        print(f"demo-m3 FAILED: {', '.join(failed)}", file=sys.stderr)
        if any("bronze = landing" in f or "every delivery" in f for f in failed):
            print(
                "bronze or the topic hold data of an earlier run: see docs/runbooks/m3.md (clean state)",
                file=sys.stderr,
            )
        return 1
    print(demo_m2.passed("demo-m3", checks, REPORT))
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("TRINO_AUTH", "oauth2")  # the verify scripts read it; Trino asks for a login under governance
    p = argparse.ArgumentParser(description="Run and verify the M3 governance demo.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    p.add_argument(
        "--days", type=int, default=demo_m2.DEFAULT_DAYS, help="simulated days after the history (default 2)"
    )
    p.add_argument("--events", type=int, help="clickstream events (default 10 per order)")
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    if not 1 <= a.days <= 30:
        p.error("--days must be in 1..30")
    events = a.events or min(clicks.DEFAULT_EVENTS, a.orders * demo_m2.EVENTS_PER_ORDER)
    if not 1 <= events <= clicks.MAX_EVENTS:
        p.error(f"--events must be in 1..{clicks.MAX_EVENTS}")
    try:
        with stack.forwarded(PROFILES):
            return demo(a.orders, a.days, events)
    except (DemoError, stack.StackError, budget.UsageError, OSError, subprocess.TimeoutExpired, KeyError) as e:
        print(f"demo-m3 FAILED: {e!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
