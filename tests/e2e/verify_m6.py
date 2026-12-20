#!/usr/bin/env python3
"""M6 checks of what the cluster answers after the pipeline ran (issue #235, docs/milestones/M6.md).

gold    every gold table has a row count and a checksum (Trino)
metrics every governed metric per persona answers (Cube REST)
access  dim_customer and fct_order_items as each persona reads them in Trino: the regional analyst sees only some
        rows and the auditor is refused
audit   the audit log names every persona, svc-cube and ai-agent for Cube's queries

Needs `etl`, `governance`, `bi` and `ai` installed, the port forwards and the pipeline run.
Prints `ok:` / `FAIL:` lines; exit 0 = every check held.
Usage: python -m tests.e2e.verify_m6 [--env PATH]
"""

from __future__ import annotations

import argparse
import os
import time
from pathlib import Path

from scripts.gen_env import read_values
from tests.e2e import verify_m4, verify_m5
from tests.e2e.verify_m4 import METRICS, PERSONAS, expect

ROOT = Path(__file__).resolve().parents[2]
GOLD = (
    "daily_revenue",
    "dim_customer",
    "dim_date",
    "dim_product",
    "fct_order_items",
    "fct_page_views",
    "orders_by_status",
)
ACCESS_TABLES = ("dim_customer", "fct_order_items")
# business_user has no direct Trino login (verify_m4)
TRINO_PERSONAS = ("data_engineer", "analyst", "regional_analyst", "data_scientist")
CHAT_PERSONAS = verify_m5.CHAT_PERSONAS
SVC_CUBE = "service-account-svc-cube"
AGENT_TAG = "ai-agent"
# when this stack ran the load: _ingested_at, and the dlt load id (a timestamp) in the name of the landing file
LOAD_COLUMNS = {"_ingested_at", "_source_file"}


def checksum_sql(table: str, columns: list[str]) -> str:
    """Every column but those of the load itself, in name order: row and column order do not change the checksum."""
    row = ", ".join(f'"{c}"' for c in sorted(set(columns) - LOAD_COLUMNS))
    return f"SELECT count(*), to_base64(checksum(ROW({row}))) FROM lakehouse.gold.{table}"


def table_state(env: dict, persona: str, table: str) -> dict:
    columns = [r[0] for r in verify_m4.trino(env, persona, f"SHOW COLUMNS FROM lakehouse.gold.{table}")]
    rows, checksum = verify_m4.trino(env, persona, checksum_sql(table, columns))[0]
    return {"rows": rows, "checksum": checksum}


def gold(env: dict) -> dict:
    return {t: table_state(env, "data_engineer", t) for t in GOLD}


def metrics(env: dict) -> dict:
    return {
        f"{persona} {cube}.{measure}": value
        for persona in PERSONAS
        for cube, (measures, _) in METRICS.items()
        for measure, value in zip(measures, verify_m4.rest_values(env, persona, cube), strict=True)
    }


def access(env: dict) -> dict:
    out = {f"{p} {t}": table_state(env, p, t) for p in TRINO_PERSONAS for t in ACCESS_TABLES}
    for table in ACCESS_TABLES:
        try:
            verify_m4.trino(env, "auditor", f"SELECT count(*) FROM lakehouse.gold.{table}")
            out[f"auditor {table}"] = "allowed"
        except Exception as e:  # noqa: BLE001 - only an access denial counts as refused
            out[f"auditor {table}"] = "denied" if "Access Denied" in str(e) else f"error: {str(e)[:200]}"
    return out


def access_checks(state: dict) -> None:
    """Parity of two stacks without masks or filters would be vacuous, so each side has to show them."""
    full = state["data_engineer dim_customer"]
    for persona in TRINO_PERSONAS[1:]:
        seen = state[f"{persona} dim_customer"]
        expect(f"access: {persona} sees masked dim_customer columns", seen["checksum"] != full["checksum"], seen)
    for table in ACCESS_TABLES:
        few, every = state[f"regional_analyst {table}"]["rows"], state[f"data_engineer {table}"]["rows"]
        expect(f"access: regional_analyst sees only some rows of {table}", 0 < few < every, (few, every))
        expect(f"access: the auditor is denied {table}", state[f"auditor {table}"] == "denied", state)


def required_audit() -> set[tuple[str, str]]:
    """(persona, client tag) rows the log has to name: every persona through Cube, chat personas through the agent."""
    return {(p, "") for p in PERSONAS} | {(p, AGENT_TAG) for p in CHAT_PERSONAS}


def audit_rows(rows: list) -> list[str]:
    """Trino rows (user, principal, agent account, client tags) -> sorted distinct lines for the personas."""
    return sorted({" ".join([r[0], r[1], r[2] or "-", r[3] or "-"]) for r in rows if r[0] in PERSONAS})


def audit_complete(lines: list[str]) -> bool:
    return all(f"{p} {SVC_CUBE} {SVC_CUBE} {tag or '-'}" in lines for p, tag in required_audit())


def audit(env: dict) -> list[str]:
    for persona in CHAT_PERSONAS:
        verify_m5.agent_load(persona, verify_m5.BY_COUNTRY)
    sql = (
        "SELECT DISTINCT user_name, principal, agent_account, client_tags FROM lakehouse.audit.events "
        f"WHERE event_type = 'query' AND principal = '{SVC_CUBE}' AND state = 'FINISHED'"
    )
    lines: list[str] = []
    for _ in range(30):
        lines = audit_rows(verify_m4.trino(env, "auditor", sql))
        if audit_complete(lines):
            break
        time.sleep(2)
    return lines


def check(env: dict) -> None:
    state: dict = {}
    for name, take in (("gold", gold), ("metrics", metrics), ("access", access), ("audit", audit)):
        try:
            state[name] = take(env)
        except Exception as e:  # noqa: BLE001 - report it and take the remaining sections
            expect(f"{name}: answered", False, repr(e))
            continue
        expect(f"{name}: answered ({len(state[name])} entries)", bool(state[name]))
    if "access" in state:
        access_checks(state["access"])
    if "audit" in state:
        expect("audit: every persona, svc-cube and ai-agent are named", audit_complete(state["audit"]), state["audit"])


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    args = ap.parse_args(argv)
    verify_m4.failures.clear()
    check(read_values(Path(args.env).read_text()))
    return 1 if verify_m4.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
