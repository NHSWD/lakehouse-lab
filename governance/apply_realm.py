#!/usr/bin/env python3
"""Re-applies deploy/compose/keycloak/realm.json to a running Keycloak (issue #146). Stdlib only.

`start --import-realm` skips a realm that already exists, so a change to the realm file never reaches an existing stack.
This overwrites the clients and users of the file through the admin API (partial import, same ${VAR} substitution from
`.env` as the image does) and touches nothing else: no database drop, no volume. A fresh stack does not need it.
Usage: apply_realm.py [--env PATH]
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REALM_FILE = ROOT / "deploy" / "compose" / "keycloak" / "realm.json"


def render(text: str, env: dict[str, str]) -> dict:
    """The realm file with every ${VAR} replaced by its value (a missing variable is an error, never an empty secret)."""
    missing = sorted(set(re.findall(r"\$\{(\w+)\}", text)) - set(env))
    if missing:
        raise KeyError(f"variables missing from the environment file: {', '.join(missing)}")
    return json.loads(re.sub(r"\$\{(\w+)\}", lambda m: json.dumps(env[m.group(1)])[1:-1], text))


def call(url: str, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers=headers or {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.load(r)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--env", default=os.environ.get("LAKEHOUSE_ENV_FILE", str(ROOT / ".env")))
    args = ap.parse_args(argv)
    sys.path.insert(0, str(ROOT))
    from scripts.gen_env import read_values

    env = read_values(Path(args.env).read_text())
    realm = render(REALM_FILE.read_text(), env)
    base = f"http://localhost:{env['PORT_KEYCLOAK']}"
    form = {
        "grant_type": "password",
        "client_id": "admin-cli",
        "username": env["KEYCLOAK_ADMIN_USER"],
        "password": env["KEYCLOAK_ADMIN_PASSWORD"],
    }
    token = call(f"{base}/realms/master/protocol/openid-connect/token", urllib.parse.urlencode(form).encode())
    body = {"ifResourceExists": "OVERWRITE", "clients": realm["clients"], "users": realm["users"]}
    headers = {"Authorization": f"Bearer {token['access_token']}", "Content-Type": "application/json"}
    try:
        res = call(f"{base}/admin/realms/{realm['realm']}/partialImport", json.dumps(body).encode(), headers)
    except urllib.error.HTTPError as e:
        print(f"partial import failed: HTTP {e.code} {e.read().decode()[:300]}", file=sys.stderr)
        return 1
    print(
        f"realm {realm['realm']}: {res.get('added', 0)} added, {res.get('overwritten', 0)} overwritten, {res.get('skipped', 0)} skipped"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
