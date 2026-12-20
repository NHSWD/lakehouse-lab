#!/usr/bin/env python3
"""Proves the audit log end to end against the running stack (issue #149, ADR-0006 s7). Stdlib only.

Runs marked queries as several personas and as `ai-agent` impersonating `analyst`, a failed login, then reads the
log as `auditor`: every query is there with the real caller and the effective user, masks and filters are flagged,
Keycloak logins (and the failed one) are there, and nobody but the auditor can read, change or drop the table. Needs
`make compose-up PROFILES=governance` (core is implied); the mask checks also need silver.customers (the M2 pipeline
run).
Usage: check_audit.py [--env PATH]   Exit 0 = every expectation held.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
import urllib.error
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from governance.check_personas import CATALOG, QueryError, statement, token  # noqa: E402

PERSONAS = ("data_engineer", "analyst", "regional_analyst", "data_scientist")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    args = ap.parse_args(argv)
    from scripts.gen_env import read_values

    env = read_values(Path(args.env).read_text())
    realm = env["KEYCLOAK_REALM"]
    keycloak = f"http://localhost:{env['PORT_KEYCLOAK']}"
    trino = f"https://localhost:{env['PORT_TRINO_HTTPS']}"
    pem = str(ROOT / "deploy" / "config" / "trino" / "tls" / "trino.pem")
    audit = f"{CATALOG}.audit.events"
    marker = "audit-check-" + uuid.uuid4().hex[:12]
    failures: list[str] = []

    def expect(label: str, ok: bool, detail: object = "") -> None:
        print(f"{'ok' if ok else 'FAIL'}: {label}" + ("" if ok else f" -> {detail}"))
        if not ok:
            failures.append(label)

    def login(persona: str) -> str:
        form = {
            "grant_type": "password",
            "client_id": "lakehouse-cli",
            "username": persona,
            "password": env["KEYCLOAK_PERSONA_PASSWORD_" + persona.upper()],
        }
        return token(keycloak, realm, form)

    def run(persona: str, sql: str, user: str | None = None, bearer: str | None = None):
        return statement(trino, sql, bearer or login(persona), user, pem)

    def denied(persona: str, sql: str, user: str | None = None, bearer: str | None = None) -> bool:
        try:
            run(persona, sql, user, bearer)
        except QueryError:
            return True
        return False

    agent = token(
        keycloak,
        realm,
        {"grant_type": "client_credentials", "client_id": "ai-agent", "client_secret": env["KEYCLOAK_AI_AGENT_SECRET"]},
    )
    cube = (
        token(
            keycloak,
            realm,
            {
                "grant_type": "client_credentials",
                "client_id": "svc-cube",
                "client_secret": env["KEYCLOAK_SVC_CUBE_SECRET"],
            },
        )
        if "KEYCLOAK_SVC_CUBE_SECRET" in env
        else None
    )
    c = CATALOG
    # 1. queries to be audited; the marker is in the text so the auditor can find exactly these statements
    for persona in PERSONAS:
        run(persona, f"SELECT '{marker}-{persona}'")
    run("ai-agent", f"SELECT '{marker}-agent'", user="analyst", bearer=agent)
    if cube:
        run("svc-cube", f"SELECT '{marker}-cube'", user="business_user", bearer=cube)
    probe = (
        f"SELECT count(*) FROM {c}.information_schema.tables WHERE table_schema = 'silver' AND table_name = 'customers'"
    )
    have_silver = run("data_engineer", probe)[0][0]
    pii = f"SELECT name FROM {c}.silver.customers LIMIT 1 /* {marker}-"
    if have_silver:
        for persona, tag in (
            ("analyst", "analyst-mask"),
            ("regional_analyst", "regional"),
            ("data_engineer", "engineer-raw"),
        ):
            run(persona, pii + tag + " */")
    denied("data_scientist", pii + "denied */")
    # 2. a failed login: Keycloak must record it
    bad = f"nobody-{marker}"
    form = {"grant_type": "password", "client_id": "lakehouse-cli", "username": bad, "password": "x"}
    try:
        token(keycloak, realm, form)
    except urllib.error.HTTPError:
        pass
    # 3. nobody but the auditor may read, change or drop the log
    for persona in PERSONAS:
        expect(f"{persona} cannot read the audit log", denied(persona, f"SELECT count(*) FROM {audit}"))
    expect(
        "ai-agent as analyst cannot read the audit log", denied("ai-agent", f"SELECT 1 FROM {audit}", "analyst", agent)
    )
    expect("data_engineer cannot drop the audit table", denied("data_engineer", f"DROP TABLE {audit}"))
    expect("data_engineer cannot drop the audit schema", denied("data_engineer", f"DROP SCHEMA {c}.audit"))
    expect(
        "data_engineer cannot read its metadata tables",
        denied("data_engineer", f'SELECT * FROM {c}.audit."events$files"'),
    )
    expect("auditor cannot delete rows", denied("auditor", f"DELETE FROM {audit}"))
    expect("auditor cannot insert rows", denied("auditor", f"INSERT INTO {audit} (event_type) VALUES ('forged')"))
    expect("auditor cannot read business data", denied("auditor", f"SELECT 1 FROM {c}.silver.customers"))

    # 4. the auditor reads it back (events arrive within seconds; Keycloak is polled every few seconds)
    pii_tags = ("analyst-mask", "regional", "engineer-raw", "denied")
    # a plain query ends in `-<name>'`, the PII reads in `-<tag> */` (so `analyst` never matches `analyst-mask`)
    needles = {t: f"{marker}-{t} */" for t in pii_tags} | {t: f"{marker}-{t}'" for t in (*PERSONAS, "agent", "cube")}
    q_sql = (
        f"SELECT principal, user_name, agent_account, state, masked, filtered, query FROM {audit} "
        f"WHERE event_type = 'query' AND strpos(query, '{marker}') > 0 AND strpos(query, 'FROM {audit}') = 0"
    )
    l_sql = (
        f"SELECT principal, state, client_id FROM {audit} WHERE event_type = 'login' "
        f"AND principal IN ('auditor', 'analyst', 'data_engineer', '{bad}') "
        "AND event_time > current_timestamp - INTERVAL '10' MINUTE"
    )
    rows, logins = [], []
    for _ in range(30):
        rows, logins = run("auditor", q_sql), run("auditor", l_sql)
        failed = any(r[0] == bad and r[1] == "LOGIN_ERROR" for r in logins)
        found = {t for r in rows for t, n in needles.items() if n in r[6]}
        wanted = {*PERSONAS, "agent", *(("cube",) if cube else ()), *(pii_tags if have_silver else ("denied",))}
        if found >= wanted and failed and any(r[0] == "auditor" for r in logins):
            break
        time.sleep(2)
    by_tag = {t: r for r in rows for t, n in needles.items() if n in r[6]}
    for persona in PERSONAS:
        r = by_tag.get(persona)
        own = bool(r) and r[:3] == [persona, persona, None] and r[3] == "FINISHED"
        expect(f"{persona}'s query is audited with its own identity", own, r)
    r = by_tag.get("agent")
    both = bool(r) and r[:3] == ["ai-agent", "analyst", "ai-agent"] and r[3] == "FINISHED"
    expect(
        "the agent's query records both identities (principal ai-agent, user analyst, agent_account ai-agent)", both, r
    )
    if cube:
        r = by_tag.get("cube")
        both = bool(r) and r[:3] == ["service-account-svc-cube", "business_user", "service-account-svc-cube"]
        expect(
            "Cube's query records both identities (principal svc-cube, user business_user, agent_account svc-cube)",
            both,
            r,
        )
    if have_silver:
        for tag, masked, filtered, label in (
            ("analyst-mask", True, False, "analyst's query on PII is flagged masked, not filtered"),
            ("regional", True, True, "regional_analyst's query is flagged masked and filtered"),
            ("engineer-raw", False, False, "data_engineer's raw read is flagged neither"),
        ):
            r = by_tag.get(tag)
            expect(label, bool(r) and r[4] is masked and r[5] is filtered, r)
    r = by_tag.get("denied")
    expect("a denied query is audited as FAILED", bool(r) and r[0] == "data_scientist" and r[3] == "FAILED", r)
    own_reads = f"SELECT 1 FROM {audit} WHERE principal = 'auditor' AND strpos(query, 'FROM {audit}') > 0 LIMIT 1"
    for _ in range(30):  # the loop above can end before the writer has flushed any of the auditor's statements
        seen = bool(run("auditor", own_reads))
        if seen:
            break
        time.sleep(2)
    expect("the auditor's own reads are audited", seen)
    writer = f"SELECT 1 FROM {audit} WHERE principal = 'service-account-svc-audit-writer' LIMIT 1"
    expect("the writer's own inserts are not audited", not run("auditor", writer))
    ok_logins = {r[0] for r in logins if r[1] == "LOGIN"}
    expect(
        "Keycloak: the persona logins are in the log", {"auditor", "analyst", "data_engineer"} <= ok_logins, logins[:5]
    )
    expect(
        "Keycloak: the failed login is in the log",
        any(r[0] == bad and r[1] == "LOGIN_ERROR" for r in logins),
        logins[:5],
    )
    print("audit ok" if not failures else f"{len(failures)} audit check(s) failed")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
