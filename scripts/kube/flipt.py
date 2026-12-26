"""Flipt, the feature-flag service (ADR-0018): the flags `make up` creates and the config of its sign-in proxy."""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path

from .common import Refused, ns
from .config import labconfig

NAMESPACES = "/api/v2/environments/default/namespaces"
GROUPS = "deploy/config/flipt/groups.toml"
# every request in one exec: a line of "<label><tab><url><tab><body>" each. The token is the pod's own environment and
# the bodies go over stdin; busybox wget is what the image has. An object that exists answers 409 and is left alone.
CREATE = """tab=$(printf '\\t')
while IFS="$tab" read -r label url body; do
  printf %s "$body" > /tmp/create.json
  if out=$(wget -q -O /dev/null --header "Authorization: Bearer $FLIPT_API_TOKEN" \\
      --header "Content-Type: application/json" --post-file /tmp/create.json "$url" 2>&1); then
    echo "$label"
  else
    case "$out" in *"409 Conflict"*) ;; *) echo "$label: $out" >&2; exit 1;; esac
  fi
done"""


def resources(namespace: str) -> str:
    return f"{NAMESPACES}/{namespace}/resources"


def flag_resource(name: str, flag: Mapping) -> dict:
    """The create request of one flag: false/true is a boolean flag, anything else a variant flag."""
    payload = {"@type": "flipt.core.Flag", "key": name, "name": name, "description": flag["about"]}
    if sorted(flag["allowed"]) == ["false", "true"]:
        payload |= {"type": "BOOLEAN_FLAG_TYPE", "enabled": flag["default"] == "true"}
    else:
        variants = [{"key": v, "name": v} for v in flag["allowed"]]
        payload |= {"type": "VARIANT_FLAG_TYPE", "enabled": True, "variants": variants}
        payload["defaultVariant"] = flag["default"]
    return {"key": name, "payload": payload}


def _about(source: str, what: str) -> str:
    """The description of every flag: the warning first, so that the list in the UI shows it."""
    return (
        "WARNING: changing this can break the running stack. A change here takes effect: not yet, "
        f"nothing reads Flipt; the stack uses deploy/{source}, and this shows what that file held when the flag was "
        f"created. {what}"
    )


def _budget_values(budgets: Mapping, table: str) -> dict[str, str]:
    """name -> value of one table of budgets.toml; a list of profiles becomes a comma separated string."""
    if table == "combination":
        return {
            re.sub(r"[^A-Za-z0-9]+", "-", c["name"]).strip("-").lower(): ",".join(c["profiles"]) for c in budgets[table]
        }
    node = budgets
    for part in table.split("."):
        node = node[part]
    return {name: str(value) for name, value in node.items() if not isinstance(value, dict)}


def declared(root: Path) -> list[tuple[dict, dict[str, dict]]]:
    """(group, name -> flag) of every group of groups.toml: all of settings.toml and budgets.toml, from the files alone
    (never the env file, so no secret can get in)."""
    settings, flags = labconfig.read_settings(root)
    values = labconfig.load(root, root / ".env.example", {})  # .env.example names nothing: the files' own values
    budgets = tomllib.loads((root / "deploy" / "budgets.toml").read_text())
    groups = tomllib.loads((root / GROUPS).read_text())["group"]

    named = sorted(n for g in groups for n in g.get("settings", []))
    if named != sorted([*settings, *flags]):
        wrong = sorted(set(named) ^ {*settings, *flags}) or sorted({n for n in named if named.count(n) > 1})
        raise Refused(f"{GROUPS}: every name of settings.toml belongs to exactly one group: {', '.join(wrong)}")
    tables = {"profiles", "k8s", "k8s.requests", "combination"}
    if sorted(g["budgets"] for g in groups if "budgets" in g) != sorted(tables) or set(budgets) != {
        t.split(".")[0] for t in tables
    }:
        raise Refused(f"{GROUPS}: every table of budgets.toml belongs to exactly one group")

    result = []
    for group in groups:
        found = {}
        for name in group.get("settings", []):
            if name in flags:
                found[name] = flags[name] | {"about": _about("settings.toml", flags[name]["about"])}
            else:
                about = _about("settings.toml", f"[settings] {name}.")
                found[name] = {"default": values[name], "allowed": [values[name]], "about": about}
        if table := group.get("budgets"):
            for name, value in _budget_values(budgets, table).items():
                about = _about("budgets.toml", f"[{table}] {name}.")
                found[name] = {"default": value, "allowed": [value], "about": about}
        result.append((group, found))
    return result


def create_flags(kubectl, root: Path, port: str) -> list[str]:
    """Creates each namespace and flag that Flipt does not have and returns the new flags as namespace/name. An existing
    one is left alone, so a value set in the UI is never overwritten."""
    api = f"http://127.0.0.1:{port}"
    lines = []
    for group, found in declared(root):
        namespace = {"key": group["key"], "name": group["name"]}
        lines.append((f"namespace:{group['key']}", api + NAMESPACES, namespace))
        lines += [
            (f"{group['key']}/{name}", api + resources(group["key"]), flag_resource(name, flag))
            for name, flag in found.items()
        ]
    stdin = "".join(f"{label}\t{url}\t{json.dumps(body)}\n" for label, url, body in lines)
    command = ("-n", ns("core"), "exec", "-i", "statefulset/flipt", "--", "sh", "-c", CREATE)
    created = kubectl(*command, stdin=stdin).split()
    return [label for label in created if not label.startswith("namespace:")]


def proxy_objects(values: Mapping[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    """(environment, Secret data) of oauth2-proxy-flipt. It adds the static token to the requests of a signed-in
    data_engineer, which takes oauth2-proxy's alpha config: that replaces the flags and variables of the provider,
    upstream and listen address."""
    realm = values["KEYCLOAK_REALM"]
    public = f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}"
    internal = f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}/protocol/openid-connect"
    alpha = {
        "server": {"bindAddress": f"0.0.0.0:{values['CPORT_OAUTH2_PROXY']}"},
        "upstreamConfig": {"upstreams": [{"id": "flipt", "path": "/", "uri": f"http://flipt:{values['CPORT_FLIPT']}"}]},
        "injectRequestHeaders": [
            {"name": "Authorization", "values": [{"secretSource": {"value": f"Bearer {values['FLIPT_API_TOKEN']}"}}]}
        ],
        "providers": [
            {
                "id": "keycloak-oidc",
                "provider": "keycloak-oidc",
                "clientID": "oauth2-proxy-flipt",
                "clientSecret": values["KEYCLOAK_CLIENT_FLIPT_PROXY_SECRET"],
                "loginURL": f"{public}/protocol/openid-connect/auth",
                "redeemURL": f"{internal}/token",
                "code_challenge_method": "S256",
                "keycloakConfig": {"roles": ["data_engineer"]},
                "oidcConfig": {
                    "issuerURL": public,
                    "skipDiscovery": True,
                    "jwksURL": f"{internal}/certs",
                    "insecureSkipNonce": True,
                    "insecureAllowUnverifiedEmail": True,
                    "emailClaim": "email",
                    "groupsClaim": "groups",
                    "userIDClaim": "email",
                    "audienceClaims": ["aud"],
                },
            }
        ],
    }
    env = {
        "OAUTH2_PROXY_COOKIE_NAME": "_oauth2_proxy_flipt",
        "OAUTH2_PROXY_COOKIE_SECURE": "false",
        "OAUTH2_PROXY_COOKIE_EXPIRE": "10h",
        # no tokens in the cookie: the browser sends every localhost cookie to every UI (#424)
        "OAUTH2_PROXY_SESSION_COOKIE_MINIMAL": "true",
        "OAUTH2_PROXY_REDIRECT_URL": f"http://localhost:{values['PORT_FLIPT']}/oauth2/callback",
        "OAUTH2_PROXY_EMAIL_DOMAINS": "*",
        "OAUTH2_PROXY_SKIP_PROVIDER_BUTTON": "true",
        "OAUTH2_PROXY_WHITELIST_DOMAINS": "localhost",
    }
    secret = {"cookie-secret": values["OAUTH2_PROXY_FLIPT_COOKIE_SECRET"], "alpha.json": json.dumps(alpha)}
    return env, secret
