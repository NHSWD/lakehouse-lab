#!/usr/bin/env python3
"""Builds Trino's file-based access control (`deploy/compose/trino/rules.json`) from the personas and the dbt PII list.

ADR-0006 s3. The checked-in JSON is this module's output (a unit test compares them); regenerate with
`python3 -m governance.rules` after changing a persona, a grant or a PII tag.
Rules match by `user` regex; the first match wins. No rule names the catalog (its name is a variable, POLARIS_CATALOG).

Persona -> access (the same query returns a different result for each):
  data_engineer     everything, raw PII
  analyst           silver and gold, PII masked
  regional_analyst  silver and gold, PII masked, customer rows limited to one region
  data_scientist    gold only, PII hashed (sha256, so it still joins)
  auditor           the `audit` schema only (G3 fills it)
  ai-agent          no grants; may only run queries as `analyst` (impersonation, M5 groundwork)
The service accounts (`service-account-svc-*`, Keycloak client credentials) get only what their job needs:
  svc-dbt, svc-dagster  build bronze, silver and gold (dbt, Dagster smoke)
  svc-e2e               full access for the demo, verify and smoke scripts
  svc-notebooks         read gold (the star-schema notebook)
Any other user matches no rule: denied. (Without `governance`, Trino runs with allow-all and no authentication.)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES_PATH = ROOT / "deploy" / "compose" / "trino" / "rules.json"

ENGINEER, ANALYST, REGIONAL, SCIENTIST, AUDITOR, AGENT = (
    "data_engineer",
    "analyst",
    "regional_analyst",
    "data_scientist",
    "auditor",
    "ai-agent",
)
SVC = "service-account-"
SVC_DBT, SVC_DAGSTER, SVC_E2E, SVC_NOTEBOOKS = (SVC + n for n in ("svc-dbt", "svc-dagster", "svc-e2e", "svc-notebooks"))
WRITERS = (SVC_DBT, SVC_DAGSTER, SVC_E2E)
PERSONAS = (ENGINEER, ANALYST, REGIONAL, SCIENTIST, AUDITOR)
# schema.table -> where the dbt PII list lives (`meta: {pii: true}` on the columns, see transform/)
PII_SOURCES = {
    "silver.customers": ROOT / "transform" / "models" / "silver" / "schema.yml",
    "gold.dim_customer": ROOT / "transform" / "snapshots" / "dim_customer.yml",
}
# The data has no country column; addresses end in "<city> <zip>". The regional analyst's "country" is this city set.
REGION_CITIES = ("Springfield", "Riverton", "Fairview", "Lakeside")
REGION_FILTER = "regexp_like(address, ', (" + "|".join(REGION_CITIES) + ") [0-9]{5}$')"

MASKS = {
    "name": "CAST('****' AS varchar)",
    "email": "CAST(regexp_replace(email, '^[^@]+', '****') AS varchar)",
    "phone": "CAST(concat('***-', substr(phone, -4)) AS varchar)",
    "address": "CAST('****' AS varchar)",
}


def hashed(column: str) -> str:
    """Deterministic and type-stable, so a hashed key still joins with another hashed key."""
    return f"CAST(to_hex(sha256(to_utf8({column}))) AS varchar)"


def pii_columns(path: Path, model: str) -> list[str]:
    """Columns of `model` tagged `meta: {pii: true}` in a dbt schema or snapshot file (indent based, no YAML lib)."""
    cols: list[str] = []
    in_model, column = False, None
    for line in path.read_text().splitlines():
        m = re.match(r"^  - name: (\S+)\s*$", line)
        if m:
            in_model, column = m.group(1) == model, None
            continue
        m = re.match(r"^      - name: (\S+)\s*$", line)
        if m:
            column = m.group(1)
        elif in_model and column and re.match(r"^        meta: \{pii: true\}\s*$", line):
            cols.append(column)
    return cols


def pii_tables() -> dict[str, list[str]]:
    return {t: pii_columns(path, t.split(".", 1)[1]) for t, path in PII_SOURCES.items()}


def _users(*names: str) -> str:
    return "|".join(names)


def build() -> dict:
    pii = pii_tables()
    users_all = _users(*PERSONAS, AGENT)
    writers = _users(*WRITERS)

    def table(user, schema, name=".*", privileges=("SELECT",), columns=None, filter_=None):
        rule = {"user": user, "schema": schema, "table": name, "privileges": list(privileges)}
        if columns:
            rule["columns"] = [{"name": c, "mask": e} for c, e in columns.items()]
        if filter_:
            rule["filter"] = filter_
        return rule

    all_privileges = ("SELECT", "INSERT", "DELETE", "UPDATE", "OWNERSHIP")
    tables = [table(_users(ENGINEER, writers), ".*", privileges=all_privileges)]
    # Iceberg metadata tables (customers$files, $snapshots, ...) expose raw column bounds and bypass masks and filters:
    # only the engineer and the writers above (first match wins) may read them; everyone else is denied.
    tables.append(table(".*", ".*", r".*\$.*", privileges=()))
    for qualified, cols in pii.items():
        schema, name = qualified.split(".", 1)
        masked = {c: MASKS[c] for c in cols}
        tables.append(table(REGIONAL, schema, name, columns=masked, filter_=REGION_FILTER))
        tables.append(table(ANALYST, schema, name, columns=masked))
        if schema == "gold":
            tables.append(table(SCIENTIST, schema, name, columns={c: hashed(c) for c in cols}))
    tables += [
        table(_users(ANALYST, REGIONAL), "silver|gold"),
        table(SCIENTIST + "|" + SVC_NOTEBOOKS, "gold"),
        table(AUDITOR, "audit"),
        # every persona may read the catalog metadata of what it can see (SHOW TABLES, DESCRIBE)
        table(users_all + "|" + SVC_NOTEBOOKS, "information_schema"),
    ]
    return {
        "catalogs": [
            {"user": ENGINEER, "allow": "all"},
            {"user": _users(ANALYST, REGIONAL, SCIENTIST, AUDITOR, SVC_NOTEBOOKS), "allow": "read-only"},
            {"user": writers, "allow": "all"},
        ],
        "schemas": [
            {"user": _users(ENGINEER, writers), "owner": True},
        ],
        "tables": tables,
        "impersonation": [{"original_user": AGENT, "new_user": ANALYST}],
    }


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    RULES_PATH.write_text(render())
    print(f"wrote {RULES_PATH.relative_to(ROOT)}", file=sys.stderr)
