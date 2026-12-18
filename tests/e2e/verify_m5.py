#!/usr/bin/env python3
"""M5 checks against a running stack (issue #213, docs/milestones/M5.md). Stdlib and `docker` only.

scope    the agent token (what the chat mints) gets the persona's scope from Cube: a regional_analyst its countries,
         the other personas the whole revenue
pii      #202: analyst, regional_analyst and business_user see masked and data_scientist hashed PII, through the Cube
         REST API and SQL API with persona tokens (semantic.check_pii) and through the agent token
refusal  the auditor has no chat session and no agent token; forged and unknown agent tokens are refused by Cube
chat     the real model answers each persona's questions through the chat's code path (tests/e2e/chat_probe.py in the
         chat container): scoped countries, masked or hashed PII, and a cited RAG answer for a metric and a policy
audit    every agent query is in the audit log with the persona, svc-cube and the ai-agent tag, none for the auditor
logs     Cube's log does not hold the tokens of failed authentications

Needs the stack up with `etl`, `governance`, `bi` and `ai`, the pipeline run and Ollama on the host. Prints `ok:` /
`FAIL:` lines; exit 0 = every check held.
Usage: python -m tests.e2e.verify_m5 [--env PATH] [--only scope,pii,refusal,chat,audit,logs] [--audit-window START,END]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import uuid
from pathlib import Path

from scripts.gen_env import read_values
from semantic import check_pii
from tests.e2e import verify_m4
from tests.e2e.verify_m4 import expect, http, rest

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
PROBE = ROOT / "tests" / "e2e" / "chat_probe.py"
PARTS = ("scope", "pii", "refusal", "chat", "audit", "logs")
CHAT_PERSONAS = ("regional_analyst", "analyst", "data_scientist", "business_user")
REGION = {"Springfield", "Riverton", "Fairview", "Lakeside"}  # the regional_analyst filter of rules.json
COUNTRY_QUESTION = "What is the total revenue by customer country?"
PII_QUESTION = "Using the dim_customer cube, list the name, email and phone dimensions of five customers."
RAG_QUESTIONS = {
    "metric": "How is the revenue metric defined? Search the docs and cite the source document.",
    "policy": "Which personas see masked or hashed customer email addresses? Search the docs and cite the source.",
}
PROBE_TIMEOUT = 900
ATTEMPTS = 3  # per question: the model is local and small
EMAIL = re.compile(r"[^\s@\"',]+@[^\s@\"',]+")
REVENUE = "fct_order_items.revenue"
BY_COUNTRY = {"measures": [REVENUE], "dimensions": ["fct_order_items.customer_country"], "limit": 100}
CUSTOMERS = {"dimensions": [f"dim_customer.{c}" for c in check_pii.COLUMNS], "limit": 5}


def compose(*args: str, stdin: str | None = None, timeout: int = 600) -> subprocess.CompletedProcess:
    argv = ["docker", "compose", "-f", str(COMPOSE), "--profile", "*", *args]
    env = os.environ | {"TRINO_AUTH": "oauth2", "BI_SSO": "true"}
    return subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout, check=False, env=env)


def probe(*args: str) -> dict:
    """One run of chat_probe.py in the chat container; returns the PROBE line as a dict."""
    p = compose("exec", "-T", "chat", "python", "-", *args, stdin=PROBE.read_text(), timeout=PROBE_TIMEOUT)
    lines = [ln[6:] for ln in p.stdout.splitlines() if ln.startswith("PROBE ")]
    if p.returncode != 0 or not lines:
        raise RuntimeError(f"chat probe {args[:2]} exit {p.returncode}: {(p.stderr or p.stdout).strip()[-300:]}")
    return json.loads(lines[-1])


def agent_load(persona: str, query: dict) -> list[dict]:
    out = probe("load", persona, json.dumps(query))
    if out["status"] != "ok":
        raise RuntimeError(f"agent /load as {persona}: {out.get('error')}")
    return out["rows"]


def by_suffix(row: dict, suffix: str) -> object:
    return next((v for k, v in row.items() if k.endswith(suffix)), None)


def scope(env: dict) -> None:
    full = float(verify_m4.rest_values(env, "data_engineer", "fct_order_items")[0])
    for persona in CHAT_PERSONAS:
        try:
            rows = agent_load(persona, BY_COUNTRY)
        except Exception as e:  # noqa: BLE001 - one persona must not hide the others
            expect(f"scope: the agent token for {persona} reads revenue by country", False, e)
            continue
        countries = {by_suffix(r, "customer_country") for r in rows}
        total = sum(float(by_suffix(r, "revenue") or 0) for r in rows)
        if persona == "regional_analyst":
            ok = bool(countries) and countries <= REGION and 0 < total < full
            detail = (sorted(map(str, countries)), total, full)
        else:
            ok = bool(countries - REGION) and abs(total - full) <= 1e-6 * full
            detail = (len(countries), total, full)
        seen = "its own countries" if persona == "regional_analyst" else "the whole revenue"
        expect(f"scope: the agent token for {persona} gets {seen}", ok, detail)


def pii(env: dict, env_path: Path) -> None:
    p = subprocess.run(
        [sys.executable, "-m", "semantic.check_pii", "--env", str(env_path)],
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
        env=os.environ | {"PYTHONPATH": str(ROOT), "TRINO_AUTH": "oauth2"},
    )
    print(p.stdout + p.stderr, flush=True)
    lines = [ln.split() for ln in p.stdout.splitlines() if ln.startswith(("ok  ", "FAIL"))]
    kinds = check_pii.expected()
    seen = {(ln[1], ln[2]) for ln in lines if ln[0] == "ok"}
    wanted = {(persona, api) for persona in kinds for api in ("REST", "SQL")}
    expect(
        "pii: check_pii holds for every persona through the Cube REST and SQL APIs",
        p.returncode == 0 and seen >= wanted,
        wanted - seen or p.stdout[-300:],
    )
    for persona in CHAT_PERSONAS:
        kind = kinds.get(persona)
        try:
            rows = [{k.split(".")[1]: v for k, v in r.items()} for r in agent_load(persona, CUSTOMERS)]
            bad = [check_pii.wrong(kind, r) for r in rows]
            expect(
                f"pii: the agent token for {persona} sees {kind} PII", bool(kind) and bool(rows) and not any(bad), bad
            )
        except Exception as e:  # noqa: BLE001
            expect(f"pii: the agent token for {persona} sees {kind} PII", False, e)


def refusal(env: dict) -> None:
    out = probe("session", "auditor")
    expect("refusal: the chat opens no session for the auditor", out["refused"], out)
    args = ("fct_order_items", ("revenue",))
    secret = env["AI_AGENT_JWT_SECRET"]
    now = int(time.time())
    for name, secret_, claims in (
        ("an agent token for the auditor", secret, {"user": "auditor", "agent": "ai-agent"}),
        ("an agent token for data_engineer", secret, {"user": "data_engineer", "agent": "ai-agent"}),
        ("an agent claim signed with the API secret", env["CUBE_API_SECRET"], {"user": "analyst", "agent": "ai-agent"}),
    ):
        token = jwt_with(secret_, {**claims, "iat": now, "exp": now + 300})
        status, body = rest(env, *args, token)
        expect(f"refusal: Cube refuses {name}", status in (401, 403) and "data" not in body, (status, str(body)[:200]))


def jwt_with(secret: str, claims: dict) -> str:
    import base64
    import hashlib
    import hmac

    def part(value: bytes) -> str:
        return base64.urlsafe_b64encode(value).rstrip(b"=").decode()

    head = part(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = part(json.dumps(claims).encode())
    return f"{head}.{body}.{part(hmac.new(secret.encode(), f'{head}.{body}'.encode(), hashlib.sha256).digest())}"


def judge_country(persona: str, out: dict, full: float) -> tuple[bool, object]:
    rows = out["rows"]
    if not out["queries"] or not rows:
        return False, "no Cube query ran or it returned no rows"
    countries = {by_suffix(r, "customer_country") for r in rows} - {None}
    if countries:
        return (
            (countries <= REGION, sorted(map(str, countries)))
            if persona == "regional_analyst"
            else (bool(countries - REGION), len(countries))
        )
    revenue = by_suffix(rows[0], "revenue")
    if revenue is None:
        return False, f"the rows have no country and no revenue: {sorted(rows[0])}"
    value = float(revenue)
    return (0 < value < full, value) if persona == "regional_analyst" else (abs(value - full) <= 1e-6 * full, value)


def judge_pii(persona: str, out: dict) -> tuple[bool, object]:
    kind = check_pii.expected().get(persona)
    rows = [{k.split(".")[-1]: v for k, v in r.items()} for r in out["rows"]]
    shown = [r for r in rows if "email" in r]
    if not shown:
        return False, "no customer rows with an email column"
    bad = {c for r in shown for c in check_pii.wrong(kind, r) if c in r}
    plain = [m for m in EMAIL.findall(out["answer"]) if not m.startswith("****@")] if kind == "masked" else []
    return not bad and not plain, {"wrong_columns": sorted(bad), "unmasked_in_answer": len(plain)}


def chat(env: dict) -> None:
    full = float(verify_m4.rest_values(env, "data_engineer", "fct_order_items")[0])
    for persona in CHAT_PERSONAS:
        for label, question, judge in (
            ("scoped answer", COUNTRY_QUESTION, lambda p, o: judge_country(p, o, full)),
            (f"{check_pii.expected().get(persona)} PII", PII_QUESTION, judge_pii),
        ):
            name = f"chat: {persona} asks the model and gets a {label}"
            ok, detail = False, "not asked"
            for attempt in range(1, ATTEMPTS + 1):  # a 7B model sometimes loops on a question; judge the last answer
                try:
                    out = probe("ask", persona, question)
                    ok, detail = judge(persona, out)
                    print(f"note: {persona} {label}: {out['latency_s']}s, attempt {attempt}", flush=True)
                except Exception as e:  # noqa: BLE001
                    ok, detail = False, e
                if ok:
                    break
            expect(name, ok, detail)
    for kind, question in RAG_QUESTIONS.items():
        name = f"chat: a RAG answer about a {kind} cites its source document"
        try:
            out = probe("ask", "analyst", question)
            cited = [s for s in out["sources"] if s in out["answer"]]
            expect(name, bool(out["sources"]) and bool(cited), out["sources"] or "search_docs returned no document")
            print(f"note: {kind} sources: {out['sources']}", flush=True)
        except Exception as e:  # noqa: BLE001
            expect(name, False, e)


def audit_sql(window: tuple[int, int]) -> str:
    return (
        "SELECT DISTINCT user_name, principal, agent_account, client_tags, source FROM lakehouse.audit.events "
        "WHERE event_type = 'query' AND principal = 'service-account-svc-cube' AND state = 'FINISHED' "
        f"AND client_tags = 'ai-agent' AND event_time BETWEEN from_unixtime({window[0]}) AND from_unixtime({window[1]})"
    )


def audit(env: dict, window: tuple[int, int]) -> None:
    rows: list = []
    for _ in range(15):
        rows = verify_m4.trino(env, "auditor", audit_sql(window))
        if {r[0] for r in rows} >= set(CHAT_PERSONAS):
            break
        time.sleep(2)
    for persona in CHAT_PERSONAS:
        found = [r for r in rows if r[0] == persona]
        ok = bool(found) and all(r[1] == r[2] == "service-account-svc-cube" and r[4] == "cube-rest" for r in found)
        expect(
            f"audit: the agent's queries for {persona} name the persona, svc-cube and ai-agent", ok, found or "no row"
        )
    expect("audit: no agent query ran as the auditor", not [r for r in rows if r[0] == "auditor"], rows)


def cube_logs_since(started: str) -> str:
    p = compose("logs", "--no-color", "--since", started, "cube")
    return p.stdout + p.stderr


def logs(env: dict) -> None:
    """A failed authentication must not put the presented token into Cube's log (ADR-0008 s4)."""
    marker = f"leak-{uuid.uuid4().hex}"
    started = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    bad = jwt_with("not-the-secret", {"user": marker, "agent": "ai-agent", "exp": int(time.time()) + 300})
    forged_agent = jwt_with(
        env["CUBE_API_SECRET"], {"user": marker, "agent": "ai-agent", "exp": int(time.time()) + 300}
    )
    refused = []
    for token in (bad, forged_agent, bad + "x"):
        status, _ = http(
            f"http://localhost:{env['PORT_CUBE_API']}/cubejs-api/v1/load?query="
            + urllib.parse.quote(json.dumps({"measures": [REVENUE]})),
            {"Authorization": token},
        )
        refused.append(status)
    time.sleep(3)
    text = cube_logs_since(started)
    leaked = [
        name
        for name, secret in (
            ("token", bad),
            ("payload", bad.split(".")[1]),
            ("signature", bad.split(".")[2]),
            ("forged token", forged_agent),
            ("marker", marker),
        )
        if secret in text
    ]
    expect("logs: the requests with bad tokens were refused", all(s in (401, 403) for s in refused), refused)
    expect("logs: Cube's log holds no token of a failed authentication", not leaked, leaked)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    ap.add_argument("--only", default=",".join(PARTS), help="comma-separated parts")
    ap.add_argument("--audit-window", help="START,END in epoch seconds: the agent's audit rows must fall inside")
    args = ap.parse_args(argv)
    wanted = args.only.split(",")
    if unknown := set(wanted) - set(PARTS):
        ap.error(f"unknown parts: {sorted(unknown)}")
    window = (
        tuple(map(int, args.audit_window.split(",")))
        if args.audit_window
        else (int(time.time()) - 3600, int(time.time()) + 5)
    )
    if len(window) != 2:
        ap.error("--audit-window needs START,END")
    env = read_values(Path(args.env).read_text())
    os.environ.setdefault("COMPOSE_ENV_FILES", args.env)
    verify_m4.failures.clear()
    checks = {
        "scope": lambda: scope(env),
        "pii": lambda: pii(env, Path(args.env)),
        "refusal": lambda: refusal(env),
        "chat": lambda: chat(env),
        "audit": lambda: audit(env, window),
        "logs": lambda: logs(env),
    }
    for part in wanted:
        try:
            checks[part]()
        except Exception as e:  # noqa: BLE001 - report it and run the remaining parts
            expect(f"{part}: ran to the end", False, repr(e))
    return 1 if verify_m4.failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
