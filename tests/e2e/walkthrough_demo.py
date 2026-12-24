"""The demo of the walkthrough (docs/walkthrough.md, issue #319): one Trino query, run as each persona.

Read-only, so it can be repeated on any installed cluster with data. Needs `core`, `etl` and `governance` and a pipeline
run. It opens its own port-forwards, so stop `make forward` first.
    uv run python -m tests.e2e.walkthrough_demo
Reads LAKEHOUSE_ENV_FILE (default: the repo-root .env).
"""

from __future__ import annotations

import sys
from pathlib import Path

from governance import check_personas as trino
from scripts import gen_env
from tests.e2e import demo_m2, stack

ROOT = Path(__file__).resolve().parents[2]
CA = ROOT / "deploy" / "config" / "trino" / "tls" / "ca.pem"
COLUMNS = ("customer_id", "name", "email", "phone")
SILVER = f"SELECT {', '.join(COLUMNS)} FROM lakehouse.silver.customers ORDER BY customer_id LIMIT 3"
GOLD = "SELECT name, email FROM lakehouse.gold.dim_customer ORDER BY dbt_scd_id LIMIT 3"
COUNT = "SELECT count(*) FROM lakehouse.silver.customers"
# persona -> (query, columns)
QUERIES = (
    ("data_engineer", SILVER, COLUMNS),
    ("analyst", SILVER, COLUMNS),
    ("regional_analyst", SILVER, COLUMNS),
    ("data_scientist", GOLD, ("name", "email")),
    ("auditor", SILVER, COLUMNS),
)


def shorten(value: object) -> str:
    text = str(value)
    return f"{text[:16]}..." if trino.HEX64.match(text) else text


def results() -> list[dict]:
    """Per persona: the query, the rows Trino returned (or its refusal) and the customers visible in silver."""
    env = gen_env.read_values(demo_m2.env_path().read_text())
    keycloak = f"http://localhost:{env['PORT_KEYCLOAK']}"
    base = f"https://localhost:{env['PORT_TRINO_HTTPS']}"
    out = []
    for persona, sql, columns in QUERIES:
        form = {
            "grant_type": "password",
            "client_id": "lakehouse-cli",
            "username": persona,
            "password": env[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"],
        }
        bearer = trino.token(keycloak, env["KEYCLOAK_REALM"], form)
        row = {"persona": persona, "sql": sql, "columns": columns, "rows": [], "error": "", "customers": None}
        try:
            row["rows"] = [[shorten(v) for v in r] for r in trino.statement(base, sql, bearer, cafile=str(CA))]
            if sql == SILVER:
                row["customers"] = trino.statement(base, COUNT, bearer, cafile=str(CA))[0][0]
        except trino.QueryError as e:
            row["error"] = str(e)
        out.append(row)
    return out


def table(columns: tuple[str, ...], rows: list[list[str]]) -> str:
    cells = [list(columns), *rows]
    widths = [max(len(r[i]) for r in cells) for i in range(len(columns))]
    return "\n".join("  " + " | ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)) for r in cells)


def main() -> int:
    with stack.forwarded(["core", "governance"]):
        for row in results():
            print(f"\n# {row['persona']}: {row['sql']}")
            print(f"  {row['error']}" if row["error"] else table(row["columns"], row["rows"]))
            if row["customers"] is not None:
                print(f"  customers visible: {row['customers']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
