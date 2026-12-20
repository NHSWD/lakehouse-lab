"""Superset settings (ADR-0007 s5). Variable values come from the container environment (Compose fills it from .env).

Keycloak login (FAB AUTH_OAUTH, issue #180) is on when `make compose-up` starts the governance profile
(BI_SSO=true); the realm roles arrive as the `groups` claim and AUTH_ROLES_MAPPING turns them into Superset roles. A
persona with no mapped role still logs in, with the empty `Public` role, and every API call is refused (the
auditor). Without governance only the local admin (and `svc-om`, the OpenMetadata reader) can log in. The `cube_sql`
database (impersonation of the logged-in user) and the dashboards are imported by import_assets.py.
"""

import os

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
if os.environ.get("BI_SSO") == "true":
    from flask_appbuilder.security.manager import AUTH_OAUTH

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
    }
