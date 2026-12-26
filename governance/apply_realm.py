#!/usr/bin/env python3
"""Re-applies deploy/config/keycloak/realm.json to a running Keycloak (issue #146). Stdlib only.

`start --import-realm` skips a realm that already exists, so a change to the realm file never reaches an existing stack.
This applies the file through the admin API (same ${VAR} substitution from `.env` as the image does): the realm's
settings are overwritten, missing roles are created, clients and their service accounts are overwritten, missing persona
users are created. An existing persona keeps its account (the apps know it by its Keycloak id) and gets the file's
password and missing roles; a role taken from a user in the file is not revoked. No database drop, no volume. A fresh
stack does not need it.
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
REALM_FILE = ROOT / "deploy" / "config" / "keycloak" / "realm.json"


def render(text: str, env: dict[str, str]) -> dict:
    """The realm file with every ${VAR} replaced by its value (a missing variable is an error)."""
    missing = sorted(set(re.findall(r"\$\{(\w+)\}", text)) - set(env))
    if missing:
        raise KeyError(f"variables missing from the environment file: {', '.join(missing)}")
    return json.loads(re.sub(r"\$\{(\w+)\}", lambda m: json.dumps(env[m.group(1)])[1:-1], text))


def call(url: str, data: bytes | None = None, headers: dict | None = None, method: str | None = None):
    """The decoded JSON answer, None for an empty one."""
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        body = r.read()
    return json.loads(body) if body else None


def apply(admin: str, realm: dict, headers: dict) -> dict:
    """Applies the rendered realm to the realm at `admin`; returns the counts of the partial import."""

    def send(path: str, body=None, method: str | None = None):
        return call(f"{admin}/{path}", None if body is None else json.dumps(body).encode(), headers, method)

    people = {u["username"]: u for u in realm["users"] if "serviceAccountClientId" not in u}
    ids = {}
    for name in people:
        found = send("users?" + urllib.parse.urlencode({"username": name, "exact": "true"}))
        if found:
            ids[name] = found[0]["id"]
    # OVERWRITE deletes and re-creates what exists: an existing role would lose its holders, a user its id
    roles = {r["name"] for r in send("roles")}
    body = {
        "ifResourceExists": "OVERWRITE",
        "roles": {"realm": [r for r in realm["roles"]["realm"] if r["name"] not in roles]},
        "clients": realm["clients"],
        "users": [u for u in realm["users"] if u["username"] not in ids],
    }
    # the realm's own settings (session lifetimes, events): the partial import only takes roles, clients and users
    settings = {k: v for k, v in realm.items() if k not in ("roles", "clients", "users")}
    call(admin, json.dumps(settings).encode(), headers, "PUT")
    res = send("partialImport", body)
    for name, uid in ids.items():
        user = people[name]
        if user.get("realmRoles"):
            send(f"users/{uid}/role-mappings/realm", [send(f"roles/{r}") for r in user["realmRoles"]])
        for credential in user.get("credentials", []):
            send(f"users/{uid}/reset-password", credential, "PUT")
    return res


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
    headers = {"Authorization": f"Bearer {token['access_token']}", "Content-Type": "application/json"}
    try:
        res = apply(f"{base}/admin/realms/{realm['realm']}", realm, headers)
    except urllib.error.HTTPError as e:
        print(f"apply failed: HTTP {e.code} {e.url.split('?')[0]} {e.read().decode()[:300]}", file=sys.stderr)
        return 1
    counts = ", ".join(f"{res.get(k, 0)} {k}" for k in ("added", "overwritten", "skipped"))
    print(f"realm {realm['realm']}: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
