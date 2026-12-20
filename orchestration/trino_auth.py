"""Trino access for the code-location container (ADR-0006 s3, issue #148).

Without the `governance` profile Trino has no authentication (TRINO_AUTH=none) and clients use plain HTTP as before.
With it (TRINO_AUTH=oauth2, set when `governance` is installed) every client logs in to Keycloak with its own
service account
(client credentials, secret from `.env`) and talks HTTPS with the generated certificate, verified. Stdlib plus
`trino`.
"""

from __future__ import annotations

import json
import os
import urllib.parse
import urllib.request


def oauth2(env=os.environ) -> bool:
    return env.get("TRINO_AUTH", "none") == "oauth2"


def principal(client: str) -> str:
    """Trino's user name for a Keycloak service account (Keycloak's default naming)."""
    return f"service-account-{client}"


def service_token(client: str, env=os.environ) -> str:
    """Access token of `svc-<client>`; the secret is read from KEYCLOAK_SVC_<CLIENT>_SECRET."""
    secret = env[f"KEYCLOAK_{client.upper().replace('-', '_')}_SECRET"]
    form = {"grant_type": "client_credentials", "client_id": client, "client_secret": secret}
    req = urllib.request.Request(env["KEYCLOAK_TOKEN_URL"], data=urllib.parse.urlencode(form).encode())
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)["access_token"]


def connect(client: str, fallback_user: str, env=os.environ, **kwargs):
    """A trino.dbapi connection: HTTPS as `client` when governance is on, else plain HTTP as `fallback_user`."""
    import trino

    if not oauth2(env):
        return trino.dbapi.connect(host=env["TRINO_HOST"], port=int(env["TRINO_PORT"]), user=fallback_user, **kwargs)
    return trino.dbapi.connect(
        host=env["TRINO_HOST"],
        port=int(env["TRINO_TLS_PORT"]),
        user=principal(client),
        http_scheme="https",
        auth=trino.auth.JWTAuthentication(service_token(client, env)),
        verify=env["TRINO_CA"],
        **kwargs,
    )


def dbt_env(env=os.environ) -> dict[str, str]:
    """Variables transform/profiles.yml reads, with a fresh token (tokens live an hour, a dbt build is minutes)."""
    if not oauth2(env):
        return {}
    return {
        "TRINO_DBT_METHOD": "jwt",
        "TRINO_JWT": service_token("svc-dbt", env),
        "TRINO_DBT_USER": principal("svc-dbt"),
    }
