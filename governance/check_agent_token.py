#!/usr/bin/env python3
"""Proves the agent token and its audit trail against the running stack (issue #210, ADR-0008 s3, s4). Stdlib only.

Mints Cube REST tokens like the chat will (HS256 `{user, agent, exp}`, signed with AI_AGENT_JWT_SECRET) and checks:
a valid persona is accepted; `auditor`, `data_engineer`, forged (API secret), expired and long-lived tokens are refused;
a plain REST token still works; then a query as an agent persona and one without the agent claim, read back by the
`auditor` from the audit log: the first row has client_tags `ai-agent`, source `cube-rest`, user_name = the persona and
principal `service-account-svc-cube`, the second has no tag. Needs `make up PROFILES=governance,bi` (core is implied).
Usage: check_agent_token.py [--env PATH]   Exit 0 = every expectation held.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from governance.check_personas import CATALOG, statement, token  # noqa: E402

PERSONA = "analyst"


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign(payload: dict, secret: str) -> str:
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    body = b64(json.dumps(payload).encode())
    sig = hmac.new(secret.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    return f"{head}.{body}.{b64(sig)}"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    args = ap.parse_args(argv)
    from scripts.gen_env import read_values

    env = read_values(Path(args.env).read_text())
    cube = f"http://localhost:{env['PORT_CUBE_API']}/cubejs-api/v1"
    agent_secret, api_secret = env["AI_AGENT_JWT_SECRET"], env["CUBE_API_SECRET"]
    now = int(time.time())
    failures: list[str] = []

    def expect(label: str, ok: bool, detail: object = "") -> None:
        print(f"{'ok' if ok else 'FAIL'}: {label}" + ("" if ok else f" -> {detail}"))
        if not ok:
            failures.append(label)

    def call(path: str, bearer: str, data: dict | None = None):
        req = urllib.request.Request(cube + path, headers={"Authorization": bearer})
        if data is not None:
            req.data = json.dumps(data).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=120) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode()[:200]

    def agent(user: str, **claims) -> str:
        return sign({"user": user, "agent": "ai-agent", "iat": now, "exp": now + 300} | claims, agent_secret)

    status, meta = call("/meta", agent(PERSONA))
    expect(f"an agent token for {PERSONA} is accepted", status == 200, (status, meta))
    for who in ("business_user", "regional_analyst", "data_scientist"):
        expect(f"an agent token for {who} is accepted", call("/meta", agent(who))[0] == 200)
    for who in ("auditor", "data_engineer", "svc-cube", "mallory"):
        status, body = call("/meta", agent(who))
        expect(f"an agent token for {who} is refused", status in (401, 403), (status, body))
    forged = sign({"user": PERSONA, "agent": "ai-agent", "exp": now + 300}, api_secret)
    expect("an agent claim signed with CUBE_API_SECRET is refused", call("/meta", forged)[0] in (401, 403))
    expect("an expired agent token is refused", call("/meta", agent(PERSONA, exp=now - 5))[0] in (401, 403))
    expect("an agent token living an hour is refused", call("/meta", agent(PERSONA, exp=now + 3600))[0] in (401, 403))
    wrong = sign({"user": PERSONA}, "x")
    expect("a token signed with the wrong secret is refused", call("/meta", wrong)[0] in (401, 403))
    plain = sign({"user": PERSONA}, api_secret)
    expect("a plain REST token (CUBE_API_SECRET, no agent claim) still works", call("/meta", plain)[0] == 200)

    # one query as the agent, one without the claim: the audit log tells them apart
    cubes = meta.get("cubes", []) if isinstance(meta, dict) else []
    measure = next((m["name"] for c in cubes for m in c.get("measures", [])), None)
    expect("Cube has a measure to query", measure is not None, cubes[:1])
    if measure:
        query = {"query": {"measures": [measure]}}
        for bearer in (f"Bearer {agent(PERSONA)}", f"Bearer {plain}"):
            for _ in range(30):  # Cube answers {"error": "Continue wait"} while the query runs
                status, body = call("/load", bearer, query)
                if not (isinstance(body, dict) and body.get("error") == "Continue wait"):
                    break
                time.sleep(2)
            print(f"info: /load -> HTTP {status}")  # a missing gold table fails the query; the audit row still exists
    realm = env["KEYCLOAK_REALM"]
    form = {
        "grant_type": "password",
        "client_id": "lakehouse-cli",
        "username": "auditor",
        "password": env["KEYCLOAK_PERSONA_PASSWORD_AUDITOR"],
    }
    bearer = token(f"http://localhost:{env['PORT_KEYCLOAK']}", realm, form)
    trino = f"https://localhost:{env['PORT_TRINO_HTTPS']}"
    pem = str(ROOT / "deploy" / "compose" / "trino" / "tls" / "trino.pem")
    sql = (
        "SELECT principal, user_name, agent_account, client_tags, source "
        f"FROM {CATALOG}.audit.events WHERE event_type = 'query' AND principal = 'service-account-svc-cube' "
        f"AND user_name = '{PERSONA}' AND event_time > current_timestamp - INTERVAL '5' MINUTE"
    )
    rows: list = []
    for _ in range(30):
        rows = statement(trino, sql, bearer, None, pem)
        if any(r[3] == "ai-agent" for r in rows) and any(r[3] is None for r in rows):
            break
        time.sleep(2)
    tagged = [r for r in rows if r[3] == "ai-agent"]
    expect(
        "the agent's query row names the persona, svc-cube and ai-agent",
        bool(tagged) and all(r[2] == "service-account-svc-cube" and r[4] == "cube-rest" for r in tagged),
        rows,
    )
    expect("a query without the agent claim has no ai-agent tag", any(r[3] is None for r in rows), rows)
    print("FAIL" if failures else "all agent-token expectations held")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
