"""Measurements for `make demo-m3` that need the code-location container (`python - <mode>` through
`kubectl exec deploy/dagster-daemon`): the dbt contract and the test gate (ADR-0006 s6).

Works on a throw-away copy of the dbt project and prints what dbt reported as one JSON line; demo_m3.py judges it.
dbt runs with the `svc-dbt` token (`orchestration.trino_auth`), so it is the same path Dagster takes. Module level is
stdlib only, so the unit tests can import the helpers on the host.

Modes: `gate`  breaks a gold contract (a column type), then breaks a silver test, in the copy only.
       The contract run builds `gold.daily_revenue`, which has to fail before it touches the table (rows counted before
       and after). The test run builds silver `orders` with an `accepted_values` test that cannot pass, and the two
       gold models that read it, which dbt has to skip.
       The silver table is rebuilt from the same SQL, so its rows stay the same.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

CODE = Path("/opt/dagster/code")
PROJECT = CODE / "transform"
CONTRACT_BREAK = ("data_type: bigint", "data_type: varchar", "- name: daily_revenue")  # old, new, after
TEST_BREAK = ("values: \"{{ var('order_statuses') }}\"", 'values: ["impossible"]', "- name: orders")
GATE_SELECT = ("orders", "daily_revenue", "orders_by_status")
CONTRACT_MODEL = "daily_revenue"


def patch(path: Path, old: str, new: str, after: str = "") -> None:
    """Replace `old` once (the first one after the text `after`); a project that no longer contains it must fail loudly,
    not pass a vacuous demo."""
    text = path.read_text()
    head, found, tail = text.partition(after) if after else ("", "", text)
    if (after and not found) or old not in tail:
        raise SystemExit(f"{path.name}: {old!r} not found after {after!r}")
    path.write_text(head + found + tail.replace(old, new, 1))


def statuses(run_results: dict) -> dict[str, str]:
    """dbt's run_results.json -> {node name: status} (`success`, `error`, `fail`, `pass`, `skipped`, ...)."""
    return {r["unique_id"].split(".")[2]: r["status"] for r in run_results["results"]}


def messages(run_results: dict) -> dict[str, str]:
    return {r["unique_id"].split(".")[2]: r.get("message") or "" for r in run_results["results"]}


def dbt_build(project: Path, select: tuple[str, ...]) -> dict:
    p = subprocess.run(
        ["dbt", "build", "--project-dir", str(project), "--profiles-dir", str(project), "--select", *select],
        capture_output=True,
        text=True,
        timeout=1500,
        check=False,
        cwd=project,
    )
    results = json.loads((project / "target" / "run_results.json").read_text())
    return {
        "exit": p.returncode,
        "statuses": statuses(results),
        "messages": messages(results),
        "tail": (p.stdout + p.stderr).strip()[-600:],
    }


def gold_rows(env) -> int:
    sys.path.insert(0, str(CODE))
    from orchestration import trino_auth

    cur = trino_auth.connect("svc-dagster", "demo", env).cursor()
    cur.execute(f"SELECT count(*) FROM {env['POLARIS_CATALOG']}.gold.{CONTRACT_MODEL}")
    return int(cur.fetchone()[0])


def gate(env) -> dict:
    sys.path.insert(0, str(CODE))
    from orchestration import trino_auth

    os.environ.update(trino_auth.dbt_env())
    with tempfile.TemporaryDirectory() as tmp:
        project = Path(tmp) / "transform"
        shutil.copytree(PROJECT, project, ignore=shutil.ignore_patterns("target", "logs", "dbt_packages"))
        patch(project / "models" / "gold" / "schema.yml", *CONTRACT_BREAK)
        before = gold_rows(env)
        contract = dbt_build(project, (CONTRACT_MODEL,))
        after = gold_rows(env)
        patch(project / "models" / "silver" / "schema.yml", *TEST_BREAK)
        gated = dbt_build(project, GATE_SELECT)
    return {"contract": contract | {"rows_before": before, "rows_after": after}, "gate": gated}


def main(argv: list[str]) -> None:
    mode = argv[0] if argv else "gate"
    if mode != "gate":
        raise SystemExit(f"unknown mode {mode!r}")
    print(json.dumps(gate(os.environ)))


if __name__ == "__main__":
    main(sys.argv[1:])
