"""The Superset audit dashboard (issue #433, ADR-0007 s5a): who is shown it and whose identity reads the log."""

import json
import re
import sys
import types
from pathlib import Path

import pytest
import requests
import yaml

from governance import rules

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "deploy" / "config"
ASSETS = CONFIG / "superset" / "assets"
REALM = json.loads((CONFIG / "keycloak" / "realm.json").read_text())


def load(path: str) -> dict:
    return yaml.safe_load((ASSETS / path).read_text())


@pytest.fixture
def superset_config(monkeypatch):
    """The image's settings file, run without Superset (only FAB's constant is needed to import it)."""
    for name in ("flask_appbuilder", "flask_appbuilder.security", "flask_appbuilder.security.manager"):
        monkeypatch.setitem(sys.modules, name, types.ModuleType(name))
    sys.modules["flask_appbuilder.security.manager"].AUTH_OAUTH = 4
    for name in (
        "SUPERSET_SECRET_KEY SUPERSET_DB_PASSWORD SUPERSET_DB_HOST SUPERSET_DB_PORT SUPERSET_DB_NAME KEYCLOAK_REALM "
        "KEYCLOAK_PUBLIC_URL KEYCLOAK_INTERNAL_URL KEYCLOAK_CLIENT_SUPERSET_SECRET"
    ).split():
        monkeypatch.setenv(name, name.lower())
    module = types.ModuleType("superset_config")
    path = ROOT / "deploy" / "images" / "superset" / "superset_config.py"
    exec(compile(path.read_text(), str(path), "exec"), module.__dict__)  # noqa: S102
    return module


def test_only_the_auditor_gets_the_superset_audit_role(superset_config):
    holders = {u["username"] for u in REALM["users"] if "superset-audit" in u.get("realmRoles", [])}
    assert holders == {"auditor"}
    (auditor,) = [u for u in REALM["users"] if u["username"] == "auditor"]
    assert [r for r in auditor["realmRoles"] if r.startswith("superset-")] == ["superset-audit"]
    mapping = superset_config.AUTH_ROLES_MAPPING
    assert [role for role, mapped in mapping.items() if "Audit" in mapped] == ["superset-audit"]
    assert superset_config.FEATURE_FLAGS["DASHBOARD_RBAC"] is True


def test_only_the_auditor_reads_the_audit_log_and_nobody_new_impersonates():
    tables = rules.build()["tables"]
    for user in (*rules.PERSONAS, rules.AGENT, rules.SVC_CUBE, "superset"):
        first = next(t for t in tables if re.fullmatch(t["user"], user) and re.fullmatch(t["schema"], "audit"))
        assert bool(first["privileges"]) is (user == rules.AUDITOR), user
    assert {r["original_user"] for r in rules.build()["impersonation"]} == {rules.AGENT, rules.SVC_CUBE}


def test_the_audit_database_uses_the_signed_in_users_token_and_holds_no_credential(superset_config):
    database = load("databases/trino_audit.yaml")
    assert database["impersonate_user"] is True and database["expose_in_sqllab"] is False
    assert database["sqlalchemy_uri"] == "trino://trino:${CPORT_TRINO_HTTPS}/${POLARIS_CATALOG}"
    client = superset_config.DATABASE_OAUTH2_CLIENTS["Trino"]
    (keycloak,) = [c for c in REALM["clients"] if c["clientId"] == client["id"]]
    assert "http://localhost:${PORT_SUPERSET}/api/v1/database/oauth2/" in keycloak["redirectUris"]
    assert any(m["config"].get("included.client.audience") == "trino" for m in keycloak["protocolMappers"])
    assert keycloak["publicClient"] and keycloak["attributes"]["pkce.code.challenge.method"] == "S256"
    assert not keycloak["directAccessGrantsEnabled"] and client["secret"] == ""


def test_every_audit_chart_reads_the_audit_dataset():
    dataset = load("datasets/trino_audit/audit_events.yaml")
    assert dataset["schema"] == "audit" and "FROM audit.events" in dataset["sql"]
    board = load("dashboards/audit.yaml")
    placed = {n["meta"]["uuid"] for n in board["position"].values() if isinstance(n, dict) and n.get("type") == "CHART"}
    charts = [yaml.safe_load(p.read_text()) for p in ASSETS.glob("charts/audit_*.yaml")]
    assert len(charts) == 4 and {c["uuid"] for c in charts} == placed
    assert {c["dataset_uuid"] for c in charts} == {dataset["uuid"]}


def test_the_connection_mutator_keeps_the_lab_ca_on_a_token_session(superset_config):
    session = requests.Session()
    params = {"connect_args": {"http_session": session, "verify": "/ca.pem"}}
    superset_config.DB_CONNECTION_MUTATOR("uri", params, "auditor", None, None)
    assert session.verify == "/ca.pem"
    assert superset_config.DB_CONNECTION_MUTATOR("uri", {}, "auditor", None, None) == ("uri", {})


@pytest.mark.parametrize(("status", "answer"), [(400, {}), (503, None)])
def test_a_dead_refresh_token_asks_for_authorization_again(superset_config, status, answer):
    class Spec:
        @classmethod
        def get_oauth2_fresh_token(cls, config, refresh_token):
            response = requests.Response()
            response.status_code = status
            raise requests.HTTPError(response=response)

    superset_config.forget_dead_tokens(Spec)
    if answer is None:
        with pytest.raises(requests.HTTPError):
            Spec.get_oauth2_fresh_token({}, "token")
    else:
        assert Spec.get_oauth2_fresh_token({}, "token") == answer


def test_the_audit_role_is_gamma_without_data_access_plus_the_audit_database():
    sys.path.insert(0, str(CONFIG / "superset"))
    try:
        import import_assets
    finally:
        sys.path.pop(0)

    def pvm(permission, view="x"):
        return types.SimpleNamespace(permission=types.SimpleNamespace(name=permission), view=view)

    role = types.SimpleNamespace(permissions=[pvm("database_access", "old")])
    gamma = types.SimpleNamespace(
        permissions=[pvm("can_read"), pvm("database_access", "cube_sql"), pvm("all_datasource_access")]
    )
    manager = types.SimpleNamespace(
        add_role=lambda name: role,
        find_role=lambda name: gamma,
        add_permission_view_menu=lambda permission, view: pvm(permission, view),
    )
    import_assets.audit_role(manager, types.SimpleNamespace(perm="trino_audit"))
    assert [(p.permission.name, p.view) for p in role.permissions] == [
        ("can_read", "x"),
        ("database_access", "trino_audit"),
    ]
