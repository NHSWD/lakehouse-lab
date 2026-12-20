#!/usr/bin/env python3
"""Proves #202 against the running stack: dim_customer PII through Cube, one persona token each, REST and SQL.

Expectations come from `rules.json` (the masks Trino enforces): `analyst`, `regional_analyst` and `business_user`
see masked PII, `data_scientist` sees SHA-256 hashes. Cube only passes the values through. Needs `make compose-up
PROFILES=etl,governance,bi` with the M2 pipeline run. The SQL half runs `psql` inside the postgres container (the
Cube SQL API is internal, no host port).
Usage: uv run python -m semantic.check_pii [--env PATH]   Exit 0 = every expectation held.
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

import jwt

ROOT = Path(__file__).resolve().parent.parent
COMPOSE = ROOT / "deploy/compose/docker-compose.yml"
RULES = ROOT / "deploy/config/trino/rules.json"
env_file_path = ROOT / ".env"
COLUMNS = ("name", "email", "phone", "address")
SHAPES = {  # what a value looks like once Trino has applied the mask of that kind
    "hashed": {c: re.compile(r"^[0-9a-fA-F]{64}$") for c in COLUMNS},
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


def sql_rows(env: dict[str, str], persona: str) -> list[dict]:
    """The Cube SQL API has no host port (ports.toml), so psql runs in the postgres container (compose network)."""
    query = f"SELECT {', '.join(COLUMNS)} FROM dim_customer LIMIT 5"
    psql = ["psql", "--csv", "-h", "cube", "-p", str(env["CPORT_CUBE_SQL"]), "-U", persona, "-d", "cube", "-c", query]
    secret = {"PGPASSWORD": env["CUBE_SQL_PASSWORD"]}
    if os.environ.get("STACK") == "k8s":
        from tests.e2e import stack  # kubectl exec, pinned to minikube; only this path needs it

        out = stack.K8s().exec("postgres", *psql, env=secret, timeout=90)
    else:
        cmd = ["docker", "compose", "-f", str(COMPOSE), "--profile", "*", "exec", "-T", "-e", "PGPASSWORD", "postgres"]
        run_env = {**os.environ, **secret, "TRINO_AUTH": os.environ.get("TRINO_AUTH", "none")}
        run_env["COMPOSE_ENV_FILES"] = os.environ.get("COMPOSE_ENV_FILES", str(env_file_path))
        out = subprocess.run([*cmd, *psql], env=run_env, capture_output=True, text=True, timeout=90, check=False)
    if out.returncode:
        # kubectl adds its own last line, which would hide what psql said
        lines = [x for x in out.stderr.strip().splitlines() if not x.startswith("command terminated")]
        raise RuntimeError(" | ".join(lines[-3:]) or "psql failed")
    return list(csv.DictReader(io.StringIO(out.stdout)))


def main(argv: list[str] | None = None) -> int:
    sys.path.insert(0, str(ROOT))
    from scripts.gen_env import read_values

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    global env_file_path
    env_file_path = p.parse_args(argv).env
    env = read_values(env_file_path.read_text())
    base = f"http://127.0.0.1:{env['PORT_CUBE_API']}"
    failures = 0
    for persona, kind in sorted(expected().items()):
        for api, rows in (
            ("REST", lambda persona=persona: rest_rows(base, env["CUBE_API_SECRET"], persona)),
            (
                "SQL",
                lambda persona=persona: sql_rows(env, persona),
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
