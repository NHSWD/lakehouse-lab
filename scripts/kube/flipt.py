"""Flipt, the feature-flag service (ADR-0018): the flags `make up` creates and the config of its sign-in proxy."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path

from .config import labflipt

NAMESPACES = labflipt.NAMESPACES
declared, resources = labflipt.declared, labflipt.resources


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


def create_flags(request, root: Path, seeds: Mapping[str, str] | None = None) -> list[str]:
    """Creates each namespace and flag that Flipt does not have and returns the new flags as namespace/name. An existing
    one keeps its value, so what was set in the UI is never overwritten; only an outdated description is replaced.
    `request` is labflipt's, holding the token."""

    def call(method: str, path: str, body: dict | None = None, ok=(200,)):
        status, answer = request(method, path, body)
        if status not in ok:
            raise labflipt.Unreachable(f"{method} {path}: HTTP {status} {answer.get('message', '')}")
        return status, answer

    created = []
    for group, found in declared(root, seeds):
        namespace = group["key"]
        call("POST", NAMESPACES, {"key": namespace, "name": group["name"]}, ok=(200, 409))
        for name, flag in found.items():
            status, _ = call("POST", resources(namespace), flag_resource(name, flag), ok=(200, 409))
            if status == 200:
                created.append(f"{namespace}/{name}")
                continue
            _, held = call("GET", f"{resources(namespace)}/flipt.core.Flag/{name}")
            payload = held["resource"]["payload"]
            if payload.get("description") != flag["about"]:
                payload["description"] = flag["about"]
                call("PUT", resources(namespace), {"key": name, "payload": payload, "revision": held["revision"]})
    return created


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
