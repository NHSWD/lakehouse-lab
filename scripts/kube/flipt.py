"""Flipt, the feature-flag service (ADR-0018): the flags `make up` creates and the config of its sign-in proxy."""

from __future__ import annotations

import json
from collections.abc import Mapping

from .common import Refused, ns

RESOURCES = "/api/v2/environments/default/namespaces/default/resources"
# the token is the pod's own environment and the flag goes over stdin; busybox wget is what the image has
POST = (
    'cat > /tmp/flag.json && wget -q -O /dev/null --header "Authorization: Bearer $FLIPT_API_TOKEN"'
    ' --header "Content-Type: application/json" --post-file /tmp/flag.json "$1"'
)


def flag_resource(name: str, flag: Mapping) -> dict:
    """The create request of one [flags] entry of deploy/settings.toml: a false/true flag is a boolean flag, any other
    a variant flag."""
    payload = {"@type": "flipt.core.Flag", "key": name, "name": name, "description": flag["about"]}
    if sorted(flag["allowed"]) == ["false", "true"]:
        payload |= {"type": "BOOLEAN_FLAG_TYPE", "enabled": flag["default"] == "true"}
    else:
        variants = [{"key": v, "name": v} for v in flag["allowed"]]
        payload |= {"type": "VARIANT_FLAG_TYPE", "enabled": True, "variants": variants}
        payload["defaultVariant"] = flag["default"]
    return {"key": name, "payload": payload}


def create_flags(kubectl, flags: Mapping[str, Mapping], port: str) -> list[str]:
    """Creates each flag that Flipt does not have and returns their names. An existing one answers 409 and is left
    alone, so a value set in the UI is never overwritten."""
    command = ("-n", ns("core"), "exec", "-i", "statefulset/flipt", "--", "sh", "-c", POST, "sh")
    created = []
    for name, flag in flags.items():
        try:
            kubectl(*command, f"http://127.0.0.1:{port}{RESOURCES}", stdin=json.dumps(flag_resource(name, flag)))
        except Refused as e:
            if "409 Conflict" not in str(e):
                raise Refused(f"flag {name}: {e}") from e
        else:
            created.append(name)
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
