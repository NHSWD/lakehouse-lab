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
  auditor           the `audit` schema only (read; written by the audit writer, issue #149)
  business_user     gold only, PII masked like `analyst`; reaches Trino only through Cube (see below), never directly
  ai-agent          no grants; may only run queries as `analyst` (impersonation, M5 groundwork)
The service accounts (`service-account-svc-*`, Keycloak client credentials) get only what their job needs:
  svc-dbt, svc-dagster  build bronze, silver and gold (dbt, Dagster smoke)
  svc-e2e               full access for the demo, verify and smoke scripts
  svc-notebooks         read gold (the star-schema notebook)
  svc-audit-writer      writes the `audit` schema only; no other user, the engineer included, may touch it
  svc-cube              no grants of its own; may only run queries as a BI persona (impersonation, ADR-0007 s2). The
                        audit row of such a query has principal `service-account-svc-cube`, user the persona and
                        agent_account svc-cube
  svc-prom              no data; may only read Trino's system information, which `/metrics` needs (ADR-0007 s4)
  svc-exporter          read-only; only `$snapshots` and `$files` metadata tables of bronze, silver and gold, never
                        the `$files` columns that carry data values (the pipeline exporter, ADR-0007 s6)
`business_user` is denied a direct Trino query by the OAuth2 user mapping of Trino (config.oauth2.properties), which
refuses that principal at login; svc-cube acting as it is a different principal and passes (checked on Trino 484).
Any other user matches no rule: denied. (Without `governance`, Trino runs with allow-all and no authentication.)
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RULES_PATH = ROOT / "deploy" / "compose" / "trino" / "rules.json"

ENGINEER, ANALYST, REGIONAL, SCIENTIST, AUDITOR, BUSINESS, AGENT = (
    "data_engineer",
    "analyst",
    "regional_analyst",
    "data_scientist",
    "auditor",
    "business_user",
    "ai-agent",
)
SVC = "service-account-"
SVC_DBT, SVC_DAGSTER, SVC_E2E, SVC_NOTEBOOKS, SVC_AUDIT, SVC_CUBE, SVC_PROM, SVC_EXPORTER = (
    SVC + n
    for n in (
        "svc-dbt",
        "svc-dagster",
        "svc-e2e",
        "svc-notebooks",
        "svc-audit-writer",
        "svc-cube",
        "svc-prom",
        "svc-exporter",
    )
)
AUDIT_SCHEMA = "audit"
WRITERS = (SVC_DBT, SVC_DAGSTER, SVC_E2E)
PERSONAS = (ENGINEER, ANALYST, REGIONAL, SCIENTIST, AUDITOR, BUSINESS)
# The personas Cube may run a query as (`CUBE_SQL_PERSONAS` in .env.example, kept equal by a test). Not the auditor.
BI_PERSONAS = (ENGINEER, ANALYST, REGIONAL, BUSINESS, SCIENTIST)
# schema.table -> where the dbt PII list lives (`meta: {pii: true}` on the columns, see transform/)
PII_SOURCES = {
    "silver.customers": ROOT / "transform" / "models" / "silver" / "schema.yml",
    "gold.dim_customer": ROOT / "transform" / "snapshots" / "dim_customer.yml",
}
# The data has no country column; addresses end in "<city> <zip>". The regional analyst's "country" is this city set.
REGION_CITIES = ("Springfield", "Riverton", "Fairview", "Lakeside")
# The gold facts carry the same city as the non-PII column `customer_country` (dbt macro customer_versions).
FACT_REGION_FILTER = "customer_country IN (" + ", ".join(f"'{c}'" for c in REGION_CITIES) + ")"
FACT_TABLES = ("fct_order_items", "fct_page_views")
# `$files` columns that carry values of the data (column bounds, partition values, encryption key metadata)
FILES_VALUE_COLUMNS = ("partition", "lower_bounds", "upper_bounds", "key_metadata", "readable_metrics")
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
    # The audit log first (first match wins): only the writer writes it, only the auditor reads it (not its `$` metadata
    # tables), and everyone else, the engineer included, is denied before the broad engineer rule below.
    tables = [
        table(SVC_AUDIT, AUDIT_SCHEMA, privileges=all_privileges),
        table(AUDITOR, AUDIT_SCHEMA, r"[^$]+"),
        table(".*", AUDIT_SCHEMA, privileges=()),
        table(_users(ENGINEER, writers), ".*", privileges=all_privileges),
    ]
    # Iceberg metadata tables (customers$files, $snapshots, ...) expose raw column bounds and bypass masks and filters:
    # only the engineer and the writers above (first match wins) may read them; everyone else is denied, except that the
    # exporter reads snapshot and file statistics, never the columns holding data values.
    exporter_files = table(SVC_EXPORTER, "bronze|silver|gold", r".*\$files")
    exporter_files["columns"] = [{"name": c, "allow": False} for c in FILES_VALUE_COLUMNS]
    tables += [exporter_files, table(SVC_EXPORTER, "bronze|silver|gold", r".*\$snapshots")]
    tables.append(table(".*", ".*", r".*\$.*", privileges=()))
    for qualified, cols in pii.items():
        schema, name = qualified.split(".", 1)
        masked = {c: MASKS[c] for c in cols}
        tables.append(table(REGIONAL, schema, name, columns=masked, filter_=REGION_FILTER))
        tables.append(table(ANALYST, schema, name, columns=masked))
        if schema == "gold":
            tables.append(table(SCIENTIST, schema, name, columns={c: hashed(c) for c in cols}))
            tables.append(table(BUSINESS, schema, name, columns=masked))
    # A dim_customer row filter does not limit the facts (ADR-0007 s3): filter them by their own column.
    for fact in FACT_TABLES:
        tables.append(table(REGIONAL, "gold", fact, filter_=FACT_REGION_FILTER))
    tables += [
        table(_users(ANALYST, REGIONAL), "silver|gold"),
        table(_users(SCIENTIST, BUSINESS, SVC_NOTEBOOKS), "gold"),
        # every persona may read the catalog metadata of what it can see (SHOW TABLES, DESCRIBE)
        table(users_all + "|" + SVC_NOTEBOOKS, "information_schema"),
    ]
    return {
        "catalogs": [
            {"user": ENGINEER, "allow": "all"},
            {"user": _users(*PERSONAS[1:], SVC_NOTEBOOKS, SVC_EXPORTER), "allow": "read-only"},
            {"user": _users(writers, SVC_AUDIT), "allow": "all"},
        ],
        "schemas": [
            # the audit schema has one owner; the broad rule below would make the engineer and the writers owners of it
            {"user": SVC_AUDIT, "schema": AUDIT_SCHEMA, "owner": True},
            {"user": ".*", "schema": AUDIT_SCHEMA, "owner": False},
            {"user": _users(ENGINEER, writers), "owner": True},
        ],
        "tables": tables,
        "system_information": [{"user": SVC_PROM, "allow": ["read"]}],
        "impersonation": [
            {"original_user": AGENT, "new_user": ANALYST},
            {"original_user": SVC_CUBE, "new_user": _users(*BI_PERSONAS)},
        ],
    }


def render() -> str:
    return json.dumps(build(), indent=2) + "\n"


if __name__ == "__main__":
    RULES_PATH.write_text(render())
    print(f"wrote {RULES_PATH.relative_to(ROOT)}", file=sys.stderr)
