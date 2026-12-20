"""`make demo-m6`: the same pipeline on Compose and on Kubernetes, then the parity check (issue #235, M6.md).

1. compose: `make compose-up` etl+governance+bi+ai as the Compose project `lakehouse-m6` (its own, fresh volumes),
   run the pipeline through Dagster, `verify_m6 snapshot compose`, remove that project with its volumes
2. k8s: `make up` with all six profiles on a new minikube cluster, `make smoke`, port-forwards,
   the same pipeline
3. verify_m2 (reconciliation, dropped file, maintenance), verify_m3 (gates), verify_m4 (with the obs checks against
   `kubectl top`), verify_m5 and the live eval, all with STACK=k8s
4. `verify_m6 snapshot k8s` and `compare`; a pod over a namespace quota must be refused; requests, limits and
   peaks go to build/m6-demo-report.md; `make down`

Clean state: no minikube cluster (`make reset CONFIRM=yes`, which also deletes the Compose volumes and `.env`) and
no running Compose stack. The demo itself does not touch the `lakehouse` project's volumes. `--from k8s` reuses
build/m6-snapshot-compose.json and the running cluster (for reruns). Needs the stack lock and Ollama. Exit 0 = every
check passed, 1 = a check or a step failed.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from ingestion import clickstream as clicks
from ingestion import orders as gen
from scripts import budget, gen_env, k8s
from tests.e2e import demo_m2, demo_m3, demo_m4, demo_m5, stack, verify_m6
from tests.e2e.demo_m2 import Check, DemoError

ROOT = Path(__file__).resolve().parents[2]
REPORT = ROOT / "build" / "m6-demo-report.md"
PROJECT = "lakehouse-m6"  # only this Compose project is ever removed with its volumes
COMPOSE_PROFILES = "etl,governance,bi,ai"
K8S_PROFILES = "etl,governance,bi,ai,obs"


def sh(*argv: str, env: dict | None = None, timeout: int = 3600, check: bool = True) -> tuple[int, str]:
    """A step with its output streamed to this demo's output and kept."""
    print(f"\n$ {' '.join(argv)}", flush=True)
    p = subprocess.Popen(
        argv,
        cwd=ROOT,
        env=os.environ | {"PYTHONPATH": str(ROOT)} | (env or {}),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        out, _ = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        p.kill()
        raise
    print(out, flush=True)
    if check and p.returncode:
        raise DemoError(f"{' '.join(argv)} failed (exit {p.returncode})")
    return p.returncode, out


def script_check(label: str, *argv: str) -> list[Check]:
    code, out = sh(sys.executable, "-m", *argv, check=False)
    lines = demo_m3.parse_lines(out)
    bad = [(name, ok, "see the log") for name, ok in lines if not ok]
    return [demo_m3.script_checks(label, code, lines, out), *bad]


def require_clean(run=k8s.run) -> None:
    rc, out, _ = run(["minikube", "profile", "list", "-o", "json"], None, 120)
    found = json.loads(out) if out.strip().startswith("{") else {}
    if any(p.get("Name") == k8s.CONTEXT for group in found.values() for p in group or []):
        hint = "make reset CONFIRM=yes (also deletes the Compose volumes and .env)"
        raise DemoError(f"a minikube cluster exists; demo-m6 starts from a clean state: {hint}")


def run_pipeline(env: dict, orders: int, days: int, events: int) -> tuple[list[Check], list]:
    demo_m2.PROFILES[:] = ["*"]
    ids = {c["Name"]: c["Service"] for c in demo_m2.on_stack("ps")}
    return demo_m4.pipeline(env, ids, orders, days, events)


def compose_side(orders: int, days: int, events: int) -> list[Check]:
    os.environ["STACK"] = "compose"
    os.environ["COMPOSE_PROJECT_NAME"] = PROJECT
    down = ["docker", "compose", "-p", PROJECT, "-f", str(stack.COMPOSE), "--profile", "*", "down", "-v"]
    env_file = os.environ["LAKEHOUSE_ENV_FILE"]
    if Path(env_file).exists():  # leftovers of an earlier run of this demo
        sh(*down)
    try:
        sh("make", "compose-up", f"PROFILES={COMPOSE_PROFILES}")
        env = gen_env.read_values(Path(env_file).read_text())
        checks, _ = run_pipeline(env, orders, days, events)
        checks = [(f"compose: {name}", ok, detail) for name, ok, detail in checks]
        checks += script_check("verify_m6 snapshot compose", "tests.e2e.verify_m6", "snapshot", "compose")
    finally:
        sh(*down, check=False)
        del os.environ["COMPOSE_PROJECT_NAME"]
    return checks


class Forward:
    """`make forward` in the background, in its own process group so that all its kubectl children end with it."""

    def __enter__(self) -> Forward:
        argv = [sys.executable, "-I", str(ROOT / "scripts" / "k8s.py"), "forward", "--profiles", K8S_PROFILES]
        self.p = subprocess.Popen(argv, cwd=ROOT, stdout=subprocess.DEVNULL, start_new_session=True)
        time.sleep(10)
        if self.p.poll() is not None:
            raise DemoError("the port-forwards did not start")
        return self

    def __exit__(self, *exc) -> None:
        os.killpg(self.p.pid, signal.SIGTERM)
        self.p.wait(timeout=30)


def pod_resources() -> dict[str, tuple[str, int, int]]:
    """service -> (namespace, memory request, memory limit) in bytes, for the running pods."""
    p = stack.backend(()).kubectl("get", "pods", "-A", "-o", "json", timeout=60)
    if p.returncode:
        raise DemoError(f"kubectl get pods: {p.stderr[-300:]}")
    names = {row["Name"]: row["Service"] for row in demo_m2.on_stack("ps")}
    out = {}
    for pod in json.loads(p.stdout)["items"]:
        meta = pod["metadata"]
        if service := names.get(f"{meta['namespace']}/{meta['name']}"):
            res = [c.get("resources", {}) for c in pod["spec"]["containers"]]
            req, lim = (sum(quantity(r.get(k, {}).get("memory", "0")) for r in res) for k in ("requests", "limits"))
            out[service] = (meta["namespace"], req, lim)
    return out


def quantity(value: str) -> int:
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "K": 10**3, "M": 10**6, "G": 10**9}
    for suffix, factor in units.items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * factor)
    return int(value)


def memory_tables(res: dict[str, tuple[str, int, int]], peak: dict[str, int], budgets: dict) -> list[str]:
    def mib(b: int) -> str:
        return f"{b / 2**20:.0f}"

    lines = ["| namespace | service | request MiB | limit MiB | peak MiB |", "|---|---|---|---|---|"]
    for service, (namespace, req, lim) in sorted(res.items(), key=lambda i: (i[1][0], i[0])):
        lines.append(f"| {namespace} | {service} | {mib(req)} | {mib(lim)} | {mib(peak.get(service, 0))} |")
    lines += ["", "| profile | requests GiB | quota GiB | limits GiB | quota GiB | peak GiB |"]
    lines.append("|---|---|---|---|---|---|")
    totals = [0.0, 0.0, 0.0]
    for profile in k8s.SUPPORTED:
        mine = [s for s, r in res.items() if r[0] == k8s.ns(profile)]
        req, lim, used = (
            sum(v) / budget.GIB
            for v in ([res[s][1] for s in mine], [res[s][2] for s in mine], [peak.get(s, 0) for s in mine])
        )
        totals = [t + v for t, v in zip(totals, (req, lim, used), strict=True)]
        lines.append(
            f"| {profile} | {req:.2f} | {budgets['k8s']['requests'][profile]:g} | {lim:.2f} "
            f"| {budgets['profiles'][profile]:g} | {used:.2f} |"
        )
    lines.append(f"| total | {totals[0]:.2f} | | {totals[1]:.2f} | | {totals[2]:.2f} |")
    return lines


def quota_checks(budgets: dict, kubectl) -> list[Check]:
    """Each namespace quota equals its budget and refuses a pod over it (server dry run: nothing starts)."""
    checks = []
    for profile in k8s.SUPPORTED:
        namespace = k8s.ns(profile)
        p = kubectl("-n", namespace, "get", "resourcequota", "budget", "-o", "json", timeout=60)
        if p.returncode:
            checks.append((f"quota {profile}", False, p.stderr.strip()[-200:]))
            continue
        status = json.loads(p.stdout)["status"]
        hard, used = (quantity(status[k]["limits.memory"]) for k in ("hard", "used"))
        want = int(budgets["profiles"][profile] * budget.GIB)
        over = f"{hard // 2**20 + 1}Mi"
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": "quota-probe", "namespace": namespace},
            "spec": {
                "containers": [
                    {
                        "name": "probe",
                        "image": "registry.k8s.io/pause:3.10",
                        "resources": {"requests": {"memory": "64Mi"}, "limits": {"memory": over}},
                    }
                ]
            },
        }
        r = kubectl("create", "--dry-run=server", "-f", "-", stdin=json.dumps(pod), timeout=60)
        refused = bool(r.returncode) and "exceeded quota" in r.stderr
        detail = f"used {used / budget.GIB:.2f} of {hard / budget.GIB:g} GiB (budget {want / budget.GIB:g}); "
        detail += f"a {over} pod was {'refused' if refused else 'not refused by the quota'}"
        checks.append((f"quota {profile}", hard == want and used <= hard and refused, detail))
    return checks


def node_size() -> str:
    cluster = k8s.Cluster()
    top = cluster.kubectl("top", "node", "--no-headers").split()
    return (
        f"Node `minikube`: {cluster.mem_total() / budget.GIB:.2f} GiB memory, "
        f"`kubectl top node` at the end: {top[3]} used ({top[4]})."
    )


def maintenance(env: dict, ids: dict[str, str]) -> list[Check]:
    """The rest of verify_m2: a dropped file fails loudly; maintenance changes no result."""
    checks = [demo_m2.drop_check(demo_m2.verify("drop-manifest-file"))]
    cport = env.get("CPORT_DAGSTER") or gen_env.load_ports(ROOT / "deploy" / "ports.toml")["CPORT_DAGSTER"]
    url = f"http://{demo_m2.on_stack('address', 'dagster-webserver', cport)}/graphql"
    before = demo_m2.verify("tables")
    demo_m2.run_job(url, demo_m2.MAINTENANCE_JOB, demo_m2.maintenance_config(), ids, "maintenance")
    return checks + demo_m2.maintenance_checks(before, demo_m2.verify("tables"))


def k8s_side(orders: int, days: int, events: int, resume: bool, skip_eval: bool, keep: bool):
    os.environ["STACK"] = "k8s"
    env_file = Path(os.environ["LAKEHOUSE_ENV_FILE"])
    checks: list[Check] = []
    if not list((ROOT / "deploy" / "k8s" / "core" / "charts").glob("*.tgz")):
        sh("make", "deps")
    sh("make", "up", f"PROFILES={K8S_PROFILES}", timeout=5400)
    sh("make", "smoke", f"PROFILES={K8S_PROFILES}")
    env = gen_env.read_values(env_file.read_text())
    with Forward():
        demo_m2.PROFILES[:] = ["*"]
        ids = {c["Name"]: c["Service"] for c in demo_m2.on_stack("ps")}
        with demo_m3.Watcher(ids) as watch:
            if not resume:
                found, _ = run_pipeline(env, orders, days, events)
                checks += [(f"k8s: {name}", ok, detail) for name, ok, detail in found]
                checks += [(f"verify_m2: {n}", ok, d) for n, ok, d in maintenance(env, ids)]
                checks += [(f"verify_m3: {n}", ok, d) for n, ok, d in demo_m3.gate_checks(demo_m3.verify("gate"))]
            checks += script_check("verify_m4", "tests.e2e.verify_m4")
            # its default audit window ends when it starts, before the queries it makes itself
            window = f"{int(time.time())},{int(time.time()) + 7200}"
            checks += script_check("verify_m5", "tests.e2e.verify_m5", "--audit-window", window)
            summary = None
            if not skip_eval:
                check, summary = demo_m5.eval_check(env_file)
                checks.append(check)
            checks += script_check("verify_m6 snapshot k8s", "tests.e2e.verify_m6", "snapshot", "k8s")
        checks += script_check("verify_m6 compare", "tests.e2e.verify_m6", "compare")
        checks += quota_checks(k8s.Cluster().budgets, stack.backend(()).kubectl)
        res = pod_resources()
        after = demo_m2.sample(ids)
        peak = {s: max(after.get(s, 0), watch.peak.get(s, 0)) for s in after.keys() | watch.peak.keys()}
        memory = [node_size(), "", *memory_tables(res, peak, k8s.Cluster().budgets)]
    if not keep:
        sh("make", "down")
    return checks, memory, summary


def render(checks: list[Check], orders: int, memory: list[str], summary: dict | None) -> str:
    lines = [f"# M6 demo report ({orders} orders)", "", "## Checks", "", "| result | check | detail |"]
    lines.append("|---|---|---|")
    lines += [f"| {'PASS' if ok else 'FAIL'} | {name} | {detail} |" for name, ok, detail in checks]
    if summary:
        lines += ["", "## Eval scores on Kubernetes", "", demo_m5.summary_line(summary), ""]
        lines += [f"- failed: {f}" for f in summary["failed"]] or ["- no failed case"]
    lines += ["", "## Memory (`kubectl top`) on Kubernetes", "", *memory]
    return "\n".join(lines) + "\n"


def demo(orders: int, days: int, events: int, resume: bool, skip_eval: bool, keep: bool) -> int:
    env_file = Path(os.environ.get("LAKEHOUSE_ENV_FILE") or ROOT / ".env").resolve()
    os.environ["LAKEHOUSE_ENV_FILE"] = os.environ["COMPOSE_ENV_FILES"] = str(env_file)
    checks: list[Check] = []
    if not resume:
        require_clean()
        sh("make", "doctor", "DOCTOR_ARGS=--profile ai")
        checks += compose_side(orders, days, events)
        if not all(ok for _, ok, _ in checks):
            raise DemoError(f"the Compose side failed: {[n for n, ok, _ in checks if not ok]}")
    found, memory, summary = k8s_side(orders, days, events, resume, skip_eval, keep)
    checks += found
    text = render(checks, orders, memory, summary)
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    if failed := [name for name, ok, _ in checks if not ok]:
        print(f"demo-m6 FAILED: {', '.join(failed)}", file=sys.stderr)
        return 1
    print(f"demo-m6 passed; report: {REPORT}; parity: {verify_m6.OUT / 'm6-parity.md'}")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("TRINO_AUTH", "oauth2")
    os.environ.setdefault("BI_SSO", "true")
    p = argparse.ArgumentParser(description="Run and verify the M6 demo.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    p.add_argument("--days", type=int, default=demo_m2.DEFAULT_DAYS, help="simulated days after the history")
    p.add_argument("--from", dest="start", choices=("start", "k8s"), default="start", help="k8s: rerun the checks")
    p.add_argument("--skip-eval", action="store_true", help="leave out the live eval (not for the milestone run)")
    p.add_argument("--keep", action="store_true", help="leave the releases installed")
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    if not 1 <= a.days <= 30:
        p.error("--days must be in 1..30")
    events = min(clicks.DEFAULT_EVENTS, a.orders * demo_m2.EVENTS_PER_ORDER)
    try:
        return demo(a.orders, a.days, events, a.start == "k8s", a.skip_eval, a.keep)
    except (DemoError, stack.StackError, k8s.Refused, OSError, subprocess.TimeoutExpired, KeyError) as e:
        print(f"demo-m6 FAILED: {e!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
