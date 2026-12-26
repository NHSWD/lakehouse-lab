"""Superset settings (ADR-0007 s5). Variable values come from the container environment (the chart fills it from .env).

Logins go through Keycloak (FAB AUTH_OAUTH, issue #180); the realm roles arrive as the `groups` claim and
AUTH_ROLES_MAPPING turns them into Superset roles. A persona with no mapped role still logs in, with the empty `Public`
role, and every API call is refused. The local admin and `svc-om` (the OpenMetadata reader) log in through the API.
The databases and the dashboards are imported by import_assets.py: `cube_sql` (impersonation of the logged-in user) and
`trino_audit` (Trino itself, with the logged-in user's own OAuth2 token, for the auditor; ADR-0007 s5a).
No Keycloak login is a Superset Admin: an Admin could repoint `trino_audit` and take the auditor's token.
"""

import os
from html import escape

import requests
from flask import abort, g, has_request_context, redirect, request, session, url_for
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
# Superset's own logout ends in "sign out everywhere" (ADR-0017)
LOGOUT_REDIRECT_URL = f"http://localhost:{os.environ['PORT_PORTAL']}/signout.html"
# realm role (the `groups` claim) -> Superset role; no match: the empty `Public` role. Re-read at every login.
AUTH_USER_REGISTRATION = True
AUTH_ROLES_SYNC_AT_LOGIN = True
AUTH_ROLES_MAPPING = {
    "superset-alpha": ["Builder"],  # Alpha without access to every database; created by import_assets.py
    "superset-sqllab": ["sql_lab"],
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


def is_audit_object(obj, session) -> bool:
    """A dataset or chart on `trino_audit`, or a dashboard that holds such a chart or is shown to the Audit role."""
    kind = type(obj).__name__
    if kind == "Dashboard":
        shown = any(role.name == "Audit" for role in obj.roles)
        return shown or any(is_audit_object(chart, session) for chart in obj.slices)
    if kind == "Slice" and obj.datasource_type == "table":
        from superset.connectors.sqla.models import SqlaTable

        obj = session.get(SqlaTable, obj.datasource_id)
    if type(obj).__name__ != "SqlaTable":
        return False
    database = obj.database
    if database is None:
        from superset.models.core import Database

        database = session.get(Database, obj.database_id)
    return database is not None and database.database_name == "trino_audit"


def guard_audit_objects(session, flush_context=None, instances=None) -> None:
    """Only an Admin writes what the auditor is shown. Superset lets whoever may create datasets or import assets
    put them on any database, or give an own dashboard to any role; this stops every such route at the metadata DB."""
    if not has_request_context() or getattr(g, "user", None) is None:  # CLI: `superset db upgrade`, `init`
        return
    changed = [*session.new, *(o for o in session.dirty if session.is_modified(o))]
    if any(is_audit_object(o, session) for o in changed):
        from superset import security_manager

        if not security_manager.is_admin():
            abort(403, "Only a Superset Admin changes the audit datasets, charts and dashboards.")


def refuse_foreign_authorization() -> None:
    """The OAuth2 callback stores the token for the user named in `state`, whoever's browser arrives. Without this,
    a link that one user started and the auditor opened would hand that user the auditor's token."""
    if request.path != "/api/v1/database/oauth2/" or "state" not in request.args:
        return
    from flask_login import current_user
    from superset.utils.oauth2 import decode_oauth2_state

    state = decode_oauth2_state(request.args["state"])
    if not current_user.is_authenticated or current_user.id != state["user_id"]:
        abort(403, "This authorization was started by another user.")


def sign_in_without_a_click():
    """`/login/` goes straight to Keycloak (#449), except after a failed sign-in, which would loop: then this shows the
    error, because Superset's login page shows no flashed message. FAB also flashes "Access is Denied" on the way to the
    login page, which is no sign-in error."""
    from flask_appbuilder.const import FLAMSG_ERR_SEC_ACCESS_DENIED
    from flask_login import current_user

    if request.method != "GET" or request.path != "/login/" or current_user.is_authenticated:
        return None
    flashed = session.pop("_flashes", [])  # taken, or they would stop every later automatic sign-in
    errors = [str(message) for _, message in flashed if str(message) != str(FLAMSG_ERR_SEC_ACCESS_DENIED)]
    if not errors:
        return redirect(url_for("AuthOAuthView.login", provider="keycloak", next=request.args.get("next")))
    retry = url_for("AuthOAuthView.login", provider="keycloak")
    return (
        "<!doctype html><title>Superset</title>"
        f'<p role="alert">{escape(" ".join(errors))}</p><p><a href="{retry}">Sign in with Keycloak</a></p>'
    )


def FLASK_APP_MUTATOR(app):  # noqa: N802 - Superset's setting name
    from sqlalchemy import event
    from sqlalchemy.orm import Session
    from superset.db_engine_specs.trino import TrinoEngineSpec

    forget_dead_tokens(TrinoEngineSpec)
    event.listen(Session, "before_flush", guard_audit_objects)
    app.before_request(refuse_foreign_authorization)
    app.before_request(sign_in_without_a_click)
