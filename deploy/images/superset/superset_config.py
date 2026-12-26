"""Superset settings (ADR-0007 s5). Variable values come from the container environment (the chart fills it from .env).

Logins go through Keycloak (FAB AUTH_OAUTH, issue #180); the realm roles arrive as the `groups` claim and
AUTH_ROLES_MAPPING turns them into Superset roles. A persona with no mapped role still logs in, with the empty `Public`
role, and every API call is refused. The local admin and `svc-om` (the OpenMetadata reader) log in through the API.
The databases and the dashboards are imported by import_assets.py: `cube_sql` (impersonation of the logged-in user) and
`trino_audit` (Trino itself, with the logged-in user's own OAuth2 token, for the auditor; ADR-0007 s5a).
"""

import os

import requests
from flask_appbuilder.security.manager import AUTH_OAUTH

SECRET_KEY = os.environ["SUPERSET_SECRET_KEY"]
SQLALCHEMY_DATABASE_URI = (
    f"postgresql+psycopg2://superset:{os.environ['SUPERSET_DB_PASSWORD']}"
    f"@{os.environ['SUPERSET_DB_HOST']}:{os.environ['SUPERSET_DB_PORT']}/{os.environ['SUPERSET_DB_NAME']}"
)
# one worker, sync SQL Lab, no Redis or Celery (ADR-0007 s5)
WTF_CSRF_ENABLED = True
TALISMAN_ENABLED = False
SUPERSET_WEBSERVER_TIMEOUT = 120

# ---- Keycloak login (G4): browser URLs use the public address, server-side calls the keycloak service ----
_realm = os.environ["KEYCLOAK_REALM"]
_public = f"{os.environ['KEYCLOAK_PUBLIC_URL']}/realms/{_realm}/protocol/openid-connect"
_internal = f"{os.environ['KEYCLOAK_INTERNAL_URL']}/realms/{_realm}/protocol/openid-connect"
AUTH_TYPE = AUTH_OAUTH
OAUTH_PROVIDERS = [
    {
        "name": "keycloak",
        "icon": "fa-key",
        "token_key": "access_token",
        "remote_app": {
            "client_id": "superset",
            "client_secret": os.environ["KEYCLOAK_CLIENT_SUPERSET_SECRET"],
            "api_base_url": _internal,  # FAB reads `<api_base_url>/userinfo` (username, email, `groups`)
            "access_token_url": f"{_internal}/token",
            "authorize_url": f"{_public}/auth",
            "request_token_url": None,
            "jwks_uri": f"{_internal}/certs",  # the `openid` scope returns an ID token, which authlib verifies
            "client_kwargs": {"scope": "openid email profile"},
        },
    }
]
# realm role (the `groups` claim) -> Superset role; no match: the empty `Public` role. Re-read at every login.
AUTH_USER_REGISTRATION = True
AUTH_ROLES_SYNC_AT_LOGIN = True
AUTH_ROLES_MAPPING = {
    "superset-admin": ["Admin"],
    "superset-alpha": ["Alpha"],
    "superset-gamma": ["Gamma"],
    "superset-audit": ["Audit"],  # created by import_assets.py
}

# ---- the audit dashboard: Trino as the signed-in user (ADR-0007 s5a) ----
# A dashboard with roles is shown to those roles (and Admin) only, whatever data access a user has.
FEATURE_FLAGS = {"DASHBOARD_RBAC": True}
# Superset asks each user once to authorize the `trino_audit` database, then sends that user's token to Trino.
DATABASE_OAUTH2_CLIENTS = {
    "Trino": {
        "id": "superset-trino",  # its own client: login tokens stay useless at Trino
        "secret": "",  # public client with PKCE; Superset's schema wants the key
        "scope": "openid",
        "authorization_request_uri": f"{_public}/auth",
        "token_request_uri": f"{_internal}/token",
    }
}


def DB_CONNECTION_MUTATOR(uri, params, username, security_manager, source):  # noqa: N802 - Superset's setting name
    """With a user token Superset passes its own HTTP session to the Trino client, which then ignores `verify`."""
    connect_args = params.get("connect_args", {})
    if "http_session" in connect_args and "verify" in connect_args:
        connect_args["http_session"].verify = connect_args["verify"]
    return uri, params


def forget_dead_tokens(spec) -> None:
    """A refresh token ends with the Keycloak session. Superset 6.1 keeps it then and fails every later query; an
    empty answer instead makes it send no token, so Trino asks for authorization again."""
    refresh = spec.get_oauth2_fresh_token.__func__

    def get_oauth2_fresh_token(cls, config, refresh_token):
        try:
            return refresh(cls, config, refresh_token)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 400:  # invalid_grant
                return {}
            raise

    spec.get_oauth2_fresh_token = classmethod(get_oauth2_fresh_token)


def FLASK_APP_MUTATOR(app):  # noqa: N802 - Superset's setting name
    from superset.db_engine_specs.trino import TrinoEngineSpec

    forget_dead_tokens(TrinoEngineSpec)
