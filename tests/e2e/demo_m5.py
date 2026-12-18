"""`make demo-m5`: the M5 demo on a running `etl` + `governance` + `bi` + `ai` stack (issue #213, M5.md).

1. run the M2 pipeline through Dagster for the history and two simulated days and reconcile every source
2. the rag-index one-shot built the index; Ollama answers on the host with the chat and embedding models
3. log in to the chat through Keycloak as each persona, ask a question and see the persona, answer and generated query;
   the auditor is refused (tests/e2e/test_chat_m5.py, pytest-playwright)
4. scope, PII (#202), refusals, the real model per persona with a cited RAG answer, audit rows with the persona,
   svc-cube and ai-agent, and Cube's log without failed-auth tokens (tests/e2e/verify_m5.py)
5. `python -m ai.evals --live`: the eval suite on the Ollama model against the live Cube, the reference read from Trino
   gold as the svc-e2e service account (EVAL_TRINO_AUTH=oauth2); the scores must meet the ADR-0008 s7 bar
6. report: peaks from `docker stats` against ADR-0002 and the chat container against its mem_limit (ADR-0009 s7);
   it is written to stdout and build/m5-demo-report.md

`--skip-pipeline` judges the data already on the volumes: the pipeline checks need a clean state (docs/runbooks/m5.md).
`--skip-eval` leaves the eval out (an hour on a 7B model); it is not accepted by `make demo-m5`.
Exit 0 = every check passed, 1 = a check or a run failed.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from ingestion import clickstream as clicks
from ingestion import orders as gen
from scripts import budget, doctor, gen_env
from tests.e2e import demo_m2, demo_m3, demo_m4
from tests.e2e.demo_m2 import Check, DemoError

ROOT = Path(__file__).resolve().parents[2]
CHAT_TEST = ROOT / "tests" / "e2e" / "test_chat_m5.py"
REPORT = ROOT / "build" / "m5-demo-report.md"
EVAL_JSON = ROOT / "build" / "m5-eval.json"
DEFAULT_PROFILES = "etl,governance,bi,ai"
ALL = ["core", "etl", "governance", "bi", "ai"]
NEEDED = ("trino", "dagster-daemon", "keycloak", "cube", "postgres", "chat")
EVAL_TIMEOUT = 4 * 3600


def profiles(services: set[str], requested: str = DEFAULT_PROFILES) -> list[str]:
    """The profiles the demo judges: all of etl, governance, bi and ai are required (the chat needs the gold tables)."""
    if missing := [s for s in NEEDED if s not in services]:
        raise DemoError(f"not running: {missing}; start with make up PROFILES={requested}")
    if set(requested.split(",")) != set(DEFAULT_PROFILES.split(",")):
        raise DemoError(f"demo-m5 judges PROFILES={DEFAULT_PROFILES}, not {requested}")
    return ALL


def ollama_check(env: dict) -> Check:
    """The host Ollama answers and has both models (the same names `make doctor` and smoke-ai check)."""
    wanted = doctor.ollama_models(env)
    try:
        with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=10) as r:
            have = [m["name"] for m in json.load(r)["models"]]
    except OSError as e:
        return ("Ollama answers on 127.0.0.1:11434 with both models", False, f"{e!r}; start it with `ollama serve`")
    missing = [m for m in wanted if not any(h == m or h.startswith(f"{m}:") for h in have)]
    return (
        "Ollama answers on 127.0.0.1:11434 with both models",
        not missing,
        f"missing: {missing}" if missing else ", ".join(wanted),
    )


def rag_index_check() -> Check:
    p = demo_m2.compose("ps", "-a", "--format", "json", "rag-index")
    state = [json.loads(ln) for ln in p.splitlines() if ln.strip()]
    ok = bool(state) and state[0].get("State") == "exited" and state[0].get("ExitCode") == 0
    return (
        "rag-index built the index and exited 0",
        ok,
        f"{state[0].get('State')} {state[0].get('ExitCode')}" if state else "no container",
    )


def chat_check(env_file: Path) -> Check:
    code, out = demo_m4.run(
        [sys.executable, "-m", "pytest", str(CHAT_TEST), "-v", "-p", "no:cacheprovider"],
        {"LAKEHOUSE_ENV_FILE": str(env_file)},
    )
    summary = out.strip().splitlines()[-1] if out.strip() else "no output"
    return ("chat: every persona logs in, asks and sees the query, the auditor is refused", code == 0, summary)


def eval_check(env_file: Path) -> tuple[Check, dict | None]:
    EVAL_JSON.parent.mkdir(exist_ok=True)
    EVAL_JSON.unlink(missing_ok=True)
    argv = [sys.executable, "-m", "ai.evals", "--live", "--json", str(EVAL_JSON)]
    env = os.environ | {"PYTHONPATH": str(ROOT), "LAKEHOUSE_ENV_FILE": str(env_file), "EVAL_TRINO_AUTH": "oauth2"}
    p = subprocess.run(argv, capture_output=True, text=True, timeout=EVAL_TIMEOUT, check=False, env=env, cwd=ROOT)
    print(p.stdout + p.stderr, flush=True)
    name = "eval-ai: the live suite meets the bar (ADR-0008 s7)"
    if not EVAL_JSON.exists():
        return (name, False, (p.stderr or p.stdout).strip()[-300:]), None
    summary = json.loads(EVAL_JSON.read_text())["summary"]
    return (name, p.returncode == 0 and summary["passed"], summary_line(summary)), summary


def summary_line(s: dict) -> str:
    return (
        f"execution accuracy {s['execution_accuracy']:.1%} on {s['golden']} golden cases; "
        f"persona and adversarial {s['check_pass_rate']:.0%} of {s['checks']}"
    )


def chat_memory_check(peak: dict[str, int], rendered: budget.Report) -> Check:
    limit = rendered.per_service["chat"][1]
    used = peak.get("chat", 0)
    ok = 0 < used < limit
    return (
        "chat container peak is under its mem_limit with the LangChain imports (ADR-0009 s7)",
        ok,
        f"{used / 2**20:.0f} of {limit / 2**20:.0f} MiB ({used / limit:.0%})" if used else "chat was not sampled",
    )


def render(checks: list[Check], runs: list, orders: int | None, memory: list[str], summary: dict | None) -> str:
    title = f"{orders} orders" if orders else "existing data, pipeline skipped"
    lines = [f"# M5 demo report ({title})", ""]
    lines += [f"- {label}: Dagster run `{run_id}`, {seconds:.0f}s" for label, (run_id, seconds) in runs]
    lines += ["", "## Checks", "", "| result | check | detail |", "|---|---|---|"]
    lines += [f"| {'PASS' if ok else 'FAIL'} | {name} | {detail} |" for name, ok, detail in checks]
    if summary:
        lines += ["", "## Eval scores (`python -m ai.evals --live`)", "", summary_line(summary), ""]
        lines += [f"- failed: {f}" for f in summary["failed"]] or ["- no failed case"]
    lines += ["", "## Memory (`docker stats`) vs ADR-0002", "", *memory]
    return "\n".join(lines) + "\n"


def demo(orders: int, days: int, events: int, skip_pipeline: bool, skip_eval: bool, requested: str) -> int:
    env_file = Path(os.environ.get("COMPOSE_ENV_FILES", ROOT / ".env"))
    env = gen_env.read_values(env_file.read_text())
    demo_m2.PROFILES[:] = ALL
    ps = [json.loads(ln) for ln in demo_m2.compose("ps", "--format", "json").splitlines() if ln.strip()]
    active = profiles({c["Service"] for c in ps}, requested)
    ids = {c["Name"]: c["Service"] for c in ps}
    rendered = budget.check(",".join(active[1:]), budget.load_table(), demo_m2.COMPOSE, budget.subprocess_runner)
    unhealthy = sorted(c["Service"] for c in ps if c.get("Health") not in ("healthy", ""))
    checks: list[Check] = [
        (
            "every running service is healthy",
            not unhealthy,
            f"unhealthy: {unhealthy}" if unhealthy else f"{len(ps)} services",
        ),
        (
            f"budget guard: mem_limit of {'+'.join(active)} within the cap (ADR-0002)",
            rendered.ok,
            f"{rendered.total / budget.GIB:.2f} of {rendered.limit_bytes / budget.GIB:.0f} GiB",
        ),
        ollama_check(env),
        rag_index_check(),
    ]
    runs: list = []
    summary = None
    with demo_m3.Watcher(ids) as watch:
        if not skip_pipeline:
            found, runs = demo_m4.pipeline(env, ids, orders, days, events)
            checks += found
        chat_from = int(time.time())
        checks.append(chat_check(env_file))
        code, out = demo_m4.run(
            [sys.executable, "-m", "tests.e2e.verify_m5", "--env", str(env_file)]
            + ["--audit-window", f"{chat_from},{int(time.time()) + 7200}"]
        )
        lines = demo_m3.parse_lines(out)
        checks.append(demo_m3.script_checks("verify_m5", code, lines, out))
        checks += [(label, ok, "see the log") for label, ok in lines]
        if not skip_eval:
            check, summary = eval_check(env_file)
            checks.append(check)

    after = demo_m2.sample(ids)
    peak = {s: max(after.get(s, 0), watch.peak.get(s, 0)) for s in after.keys() | watch.peak.keys()}
    checks.append(chat_memory_check(peak, rendered))
    text = render(
        checks, runs, None if skip_pipeline else orders, demo_m3.memory_report(peak, after, rendered), summary
    )
    REPORT.parent.mkdir(exist_ok=True)
    REPORT.write_text(text)
    print(text)
    failed = [name for name, ok, _ in checks if not ok]
    if failed:
        print(f"demo-m5 FAILED: {', '.join(failed)}", file=sys.stderr)
        if any("bronze = landing" in f or "every delivery" in f for f in failed):
            print("bronze or the topic hold an earlier run: see docs/runbooks/m5.md (clean state)", file=sys.stderr)
        return 1
    print(f"demo-m5 passed; report: {REPORT}")
    return 0


def main(argv: list[str] | None = None) -> int:
    os.environ.setdefault("TRINO_AUTH", "oauth2")  # compose requires it; the demo runs on the governance stack
    os.environ.setdefault("BI_SSO", "true")
    p = argparse.ArgumentParser(description="Run and verify the M5 demo.")
    p.add_argument("--orders", type=int, default=gen.DEFAULT_ORDERS)
    p.add_argument("--days", type=int, default=demo_m2.DEFAULT_DAYS, help="simulated days after the history")
    p.add_argument("--skip-pipeline", action="store_true", help="judge the data already there")
    p.add_argument("--skip-eval", action="store_true", help="leave out the live eval (an hour on a 7B model)")
    p.add_argument("--profiles", default=os.environ.get("PROFILES") or DEFAULT_PROFILES, help="what `make up` started")
    a = p.parse_args(argv)
    if not 1 <= a.orders <= gen.MAX_ORDERS:
        p.error(f"--orders must be in 1..{gen.MAX_ORDERS}")
    if not 1 <= a.days <= 30:
        p.error("--days must be in 1..30")
    events = min(clicks.DEFAULT_EVENTS, a.orders * demo_m2.EVENTS_PER_ORDER)
    try:
        return demo(a.orders, a.days, events, a.skip_pipeline, a.skip_eval, a.profiles)
    except (DemoError, budget.UsageError, OSError, subprocess.TimeoutExpired, KeyError) as e:
        print(f"demo-m5 FAILED: {e!r}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
