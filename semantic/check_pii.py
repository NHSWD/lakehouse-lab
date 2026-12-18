#!/usr/bin/env python3
"""Proves #202 against the running stack: dim_customer PII through Cube, one persona token each, REST and SQL.

Expectations come from `rules.json` (the masks Trino enforces): `analyst`, `regional_analyst` and `business_user` see
masked PII, `data_scientist` sees SHA-256 hashes. Cube only passes the values through. Needs
`make up PROFILES=etl,governance,bi` with the M2 pipeline run.
Usage: uv run python -m semantic.check_pii [--env PATH]   Exit 0 = every expectation held.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import jwt
import psycopg

ROOT = Path(__file__).resolve().parent.parent
RULES = ROOT / "deploy/compose/trino/rules.json"
COLUMNS = ("name", "email", "phone", "address")
SHAPES = {  # what a value looks like once Trino has applied the mask of that kind
    "hashed": {c: re.compile(r"^[0-9a-f]{64}$") for c in COLUMNS},
    "masked": {
        "name": re.compile(r"^\*\*\*\*$"),
        "email": re.compile(r"^\*\*\*\*@.+"),
        "phone": re.compile(r"^\*\*\*-\d{4}$"),
        "address": re.compile(r"^\*\*\*\*$"),
    },
}


def mask_kind(mask: str) -> str:
    return "hashed" if "sha256" in mask else "masked"


def expected(rules: dict | None = None) -> dict[str, str]:
    """persona -> `masked` or `hashed`, read from the gold.dim_customer rules; every persona rule must be uniform."""
    rules = rules or json.loads(RULES.read_text())
    out: dict[str, str] = {}
    for t in rules["tables"]:
        if t.get("schema") == "gold" and t.get("table") == "dim_customer" and t.get("columns"):
            kinds = {mask_kind(c["mask"]) for c in t["columns"] if c["name"] in COLUMNS and c.get("mask")}
            if len(kinds) == 1 and {c["name"] for c in t["columns"]} >= set(COLUMNS):
                out[t["user"]] = kinds.pop()
    return out


def wrong(kind: str, row: dict[str, str]) -> list[str]:
    return [c for c in COLUMNS if not SHAPES[kind][c].match(str(row.get(c)))]


def rest_rows(base: str, secret: str, persona: str, agent: bool = False) -> list[dict]:
    claims = {"user": persona, "exp": int(time.time()) + 300}
    q = json.dumps({"dimensions": [f"dim_customer.{c}" for c in COLUMNS], "limit": 5})
    req = urllib.request.Request(f"{base}/cubejs-api/v1/load?query={urllib.parse.quote(q)}")
    req.add_header("Authorization", jwt.encode(claims, secret, algorithm="HS256"))
    for _ in range(30):
        with urllib.request.urlopen(req, timeout=60) as r:
            body = json.load(r)
        if body.get("error") != "Continue wait":
            return [{k.split(".")[1]: v for k, v in row.items()} for row in body["data"]]
        time.sleep(1)
    raise TimeoutError("Cube kept answering 'Continue wait'")


def sql_rows(host: str, port: int, password: str, persona: str) -> list[dict]:
    with psycopg.connect(
        host=host, port=port, user=persona, password=password, dbname="cube", connect_timeout=10
    ) as con:
        cur = con.execute(f"SELECT {', '.join(COLUMNS)} FROM dim_customer LIMIT 5")
        return [dict(zip(COLUMNS, r, strict=True)) for r in cur.fetchall()]


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(ROOT))
    from scripts.gen_env import read_values

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    env = read_values(p.parse_args(argv).env.read_text())
    base = f"http://127.0.0.1:{env['PORT_CUBE_API']}"
    failures = 0
    for persona, kind in sorted(expected().items()):
        for api, rows in (
            ("REST", lambda persona=persona: rest_rows(base, env["CUBE_API_SECRET"], persona)),
            (
                "SQL",
                lambda persona=persona: sql_rows(
                    "127.0.0.1", int(env["PORT_CUBE_SQL"]), env["CUBE_SQL_PASSWORD"], persona
                ),
            ),
        ):
            try:
                got = rows()
                bad = [wrong(kind, r) for r in got]
                ok = bool(got) and not any(bad)
                detail = f"{len(got)} rows, expected {kind}" + (
                    "" if ok else f", wrong columns {sorted({c for b in bad for c in b})}"
                )
            except Exception as e:  # noqa: BLE001 - report which persona and API failed, never the values
                ok, detail = False, f"{type(e).__name__}: {e}"[:200]
            failures += not ok
            print(f"{'ok  ' if ok else 'FAIL'} {persona:17} {api:4} {detail}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
