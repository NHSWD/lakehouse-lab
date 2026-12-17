#!/usr/bin/env python3
"""Runs the same Trino query as each persona and checks the expected result (issue #146, ADR-0006 s3). Stdlib only.

Needs the stack up with `core` and `governance` and the M2 pipeline run (silver.customers and gold.dim_customer filled).
Tokens come from Keycloak (the `lakehouse-cli` password grant for personas, client credentials for `ai-agent`);
queries go to Trino over HTTPS with the generated certificate (verified, not skipped). Then Polaris is asked
directly as the `data_scientist` principal. Reads the same variables as the Compose stack (`.env`).
Exit 0 = every expectation held.
Usage: check_personas.py [--env PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CATALOG = "lakehouse"
PLAIN = "SELECT customer_id, name, email, phone, address FROM {c}.silver.customers ORDER BY customer_id LIMIT 3"
GOLD = "SELECT name, email FROM {c}.gold.dim_customer ORDER BY dbt_scd_id LIMIT 3"
COUNT = "SELECT count(*) FROM {c}.silver.customers"
GOLD_COUNT = "SELECT count(*) FROM {c}.gold.dim_customer"
HEX64 = re.compile(r"^[0-9A-Fa-f]{64}$")


class QueryError(Exception):
    """A query the server refused; `message` is Trino's error text."""


def statement(base: str, sql: str, token: str, user: str | None = None, cafile: str | None = None, timeout: int = 120):
    """Runs one statement through the Trino REST protocol and returns all rows."""
    ctx = ssl.create_default_context(cafile=cafile) if base.startswith("https") else None
    headers = {"Authorization": f"Bearer {token}"}
    if user:
        headers["X-Trino-User"] = user
    req = urllib.request.Request(base + "/v1/statement", data=sql.encode(), headers=headers, method="POST")
    rows, deadline = [], time.monotonic() + timeout
    while True:
        with urllib.request.urlopen(req, timeout=30, context=ctx) as r:
            body = json.load(r)
        if "error" in body:
            raise QueryError(body["error"]["message"])
        rows += body.get("data", [])
        if "nextUri" not in body:
            return rows
        if time.monotonic() > deadline:
            raise TimeoutError(sql)
        req = urllib.request.Request(body["nextUri"], headers=headers)


def token(keycloak: str, realm: str, form: dict) -> str:
    url = f"{keycloak}/realms/{realm}/protocol/openid-connect/token"
    with urllib.request.urlopen(
        urllib.request.Request(url, data=urllib.parse.urlencode(form).encode()), timeout=30
    ) as r:
        return json.load(r)["access_token"]


def polaris_status(url: str, bearer: str, path: str) -> int:
    req = urllib.request.Request(url + path, headers={"Authorization": f"Bearer {bearer}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    args = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    from scripts.gen_env import read_values

    env = read_values(Path(args.env).read_text())
    realm = env["KEYCLOAK_REALM"]
    keycloak = f"http://localhost:{env['PORT_KEYCLOAK']}"
    trino = f"https://localhost:{env['PORT_TRINO_HTTPS']}"
    pem = str(ROOT / "deploy" / "compose" / "trino" / "tls" / "trino.pem")
    failures: list[str] = []

    def expect(label: str, ok: bool, detail: object = "") -> None:
        print(f"{'ok' if ok else 'FAIL'}: {label}" + ("" if ok else f" -> {detail}"))
        if not ok:
            failures.append(label)

    def tok(persona: str) -> str:
        password = env["KEYCLOAK_PERSONA_PASSWORD_" + persona.upper()]
        form = {"grant_type": "password", "client_id": "lakehouse-cli", "username": persona, "password": password}
        return token(keycloak, realm, form)

    def run(persona: str, sql: str, user: str | None = None, bearer: str | None = None):
        return statement(trino, sql.format(c=CATALOG), bearer or tok(persona), user, pem)

    def denied(persona: str, sql: str, user: str | None = None, bearer: str | None = None) -> str | None:
        try:
            run(persona, sql, user, bearer)
        except QueryError as e:
            return str(e)
        return None

    # the expected total is what the engineer sees
    total = run("data_engineer", COUNT)[0][0]
    gold_total = run("data_engineer", GOLD_COUNT)[0][0]
    if not total:
        print("FAIL: silver.customers is empty; run the pipeline first (make demo-m2)")
        return 1
    eng = run("data_engineer", PLAIN)
    expect("data_engineer sees raw PII", all("@" in r[2] and r[1] != "****" and r[4] != "****" for r in eng), eng[:1])

    for persona in ("analyst", "regional_analyst"):
        rows = run(persona, PLAIN)
        masked = all(
            r[1] == "****" and r[2].startswith("****@") and r[3].startswith("***-") and r[4] == "****" for r in rows
        )
        expect(f"{persona} sees masked PII", masked and bool(rows), rows[:1])
        # the key column is not PII: the same customers come back
        expect(
            f"{persona} sees the same customer ids",
            [r[0] for r in rows] == [r[0] for r in eng] or persona == "regional_analyst",
        )
    n = run("analyst", COUNT)[0][0]
    expect("analyst sees all rows", n == total, (n, total))
    n = run("regional_analyst", COUNT)[0][0]
    expect("regional_analyst sees only its region's rows", 0 < n < total, (n, total))
    n = run("regional_analyst", GOLD_COUNT)[0][0]
    expect("regional_analyst row filter also holds on gold.dim_customer", 0 < n < gold_total, (n, gold_total))

    err = denied("data_scientist", PLAIN)
    expect("data_scientist is denied silver", err is not None, "query succeeded")
    rows = run("data_scientist", GOLD)
    expect(
        "data_scientist sees hashed PII on gold",
        bool(rows) and all(HEX64.match(r[0]) and HEX64.match(r[1]) for r in rows),
        rows[:1],
    )
    expect("data_scientist sees all gold rows", run("data_scientist", GOLD_COUNT)[0][0] == gold_total)
    hashed = run("data_scientist", "SELECT count(DISTINCT email) FROM {c}.gold.dim_customer")[0][0]
    raw = run("data_engineer", "SELECT count(DISTINCT email) FROM {c}.gold.dim_customer")[0][0]
    expect("hashed email keeps its cardinality (joins still work)", hashed == raw, (hashed, raw))

    for sql in (PLAIN, GOLD):
        expect(f"auditor is denied: {sql[:40]}...", denied("auditor", sql) is not None, "query succeeded")

    # Iceberg metadata tables carry raw column bounds, so they are denied to everyone but the engineer
    meta = (
        "SELECT json_extract_scalar(readable_metrics, '$.email.lower_bound') "
        'FROM {c}.silver."customers$files" LIMIT 1',
        'SELECT count(*) FROM {c}.gold."dim_customer$files"',
    )
    for persona in ("analyst", "regional_analyst", "data_scientist", "auditor"):
        for sql in meta:
            expect(f"{persona} is denied metadata tables: {sql[-28:]}", denied(persona, sql) is not None, "succeeded")
    expect("data_engineer may read metadata tables", bool(run("data_engineer", meta[1])))

    # ai-agent: no grants of its own; may run as analyst and nothing else
    agent = token(
        keycloak,
        realm,
        {"grant_type": "client_credentials", "client_id": "ai-agent", "client_secret": env["KEYCLOAK_AI_AGENT_SECRET"]},
    )
    expect("ai-agent has no grants of its own", denied("ai-agent", PLAIN, bearer=agent) is not None, "query succeeded")
    rows = run("ai-agent", PLAIN, user="analyst", bearer=agent)
    expect("ai-agent as analyst sees masked PII", bool(rows) and all(r[2].startswith("****@") for r in rows), rows[:1])
    expect(
        "ai-agent cannot impersonate data_engineer",
        denied("ai-agent", PLAIN, user="data_engineer", bearer=agent) is not None,
        "query succeeded",
    )
    expect(
        "analyst cannot impersonate data_engineer",
        denied("analyst", PLAIN, user="data_engineer") is not None,
        "query succeeded",
    )

    # BI identities (issue #180): business_user never reaches Trino directly; svc-cube may only act as a BI persona
    if "KEYCLOAK_SVC_CUBE_SECRET" in env and "KEYCLOAK_PERSONA_PASSWORD_BUSINESS_USER" in env:
        try:
            tok("business_user")
            direct = run("business_user", "SELECT 1")
        except (urllib.error.HTTPError, QueryError):
            direct = None
        expect("business_user is refused a direct Trino login", direct is None, direct)
        cube = token(
            keycloak,
            realm,
            {
                "grant_type": "client_credentials",
                "client_id": "svc-cube",
                "client_secret": env["KEYCLOAK_SVC_CUBE_SECRET"],
            },
        )
        expect(
            "svc-cube has no grants of its own", denied("svc-cube", GOLD_COUNT, bearer=cube) is not None, "succeeded"
        )
        rows = run("svc-cube", GOLD, user="business_user", bearer=cube)
        expect(
            "svc-cube as business_user sees masked PII on gold", bool(rows) and rows[0][1].startswith("****@"), rows[:1]
        )
        expect(
            "business_user (via Cube) is denied silver",
            denied("svc-cube", COUNT, "business_user", cube) is not None,
            "ok",
        )
        expect(
            "svc-cube cannot act as the auditor",
            denied("svc-cube", "SELECT 1", "auditor", cube) is not None,
            "query succeeded",
        )
    # Polaris: the data_scientist principal reads gold and is refused silver, whatever Trino would allow
    polaris = f"http://localhost:{env['PORT_POLARIS_API']}"
    form = urllib.parse.urlencode(
        {
            "grant_type": "client_credentials",
            "client_id": env["POLARIS_DATA_SCIENTIST_CLIENT_ID"],
            "client_secret": env["POLARIS_DATA_SCIENTIST_CLIENT_SECRET"],
            "scope": "PRINCIPAL_ROLE:ALL",
        }
    ).encode()
    with urllib.request.urlopen(
        urllib.request.Request(f"{polaris}/api/catalog/v1/oauth/tokens", data=form), timeout=30
    ) as r:
        ptoken = json.load(r)["access_token"]
    base = f"/api/catalog/v1/{env['POLARIS_CATALOG']}/namespaces"
    gold = polaris_status(polaris, ptoken, f"{base}/gold/tables/dim_customer")
    silver = polaris_status(polaris, ptoken, f"{base}/silver/tables/customers")
    expect("Polaris: data_scientist loads a gold table", gold == 200, gold)
    expect("Polaris: data_scientist is denied a silver table load", silver == 403, silver)
    print("personas ok" if not failures else f"{len(failures)} persona check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
