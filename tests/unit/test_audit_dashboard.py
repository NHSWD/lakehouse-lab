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


def fake(monkeypatch, name: str, **attributes) -> None:
    """A stand-in for a module only the Superset image has."""
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    monkeypatch.setitem(sys.modules, name, module)


class Forbidden(Exception):
    pass


def abort(status, message):
    raise Forbidden(status, message)


@pytest.fixture
def superset_config(monkeypatch):
    """The image's settings file, run without Superset (only FAB's constant is needed to import it)."""
    unused = dict.fromkeys(["g", "has_request_context", "request", "redirect", "session", "url_for"])
    fake(monkeypatch, "flask", abort=abort, **unused)
    fake(monkeypatch, "flask_appbuilder")
    fake(monkeypatch, "flask_appbuilder.security")
    fake(monkeypatch, "flask_appbuilder.security.manager", AUTH_OAUTH=4)
    for name in (
        "SUPERSET_SECRET_KEY SUPERSET_DB_PASSWORD SUPERSET_DB_HOST SUPERSET_DB_PORT SUPERSET_DB_NAME KEYCLOAK_REALM "
        "KEYCLOAK_PUBLIC_URL KEYCLOAK_INTERNAL_URL KEYCLOAK_CLIENT_SUPERSET_SECRET PORT_PORTAL"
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


def test_no_keycloak_login_becomes_a_superset_admin(superset_config):
    mapped = {role for roles in superset_config.AUTH_ROLES_MAPPING.values() for role in roles}
    assert mapped == {"Builder", "Audit", "Gamma", "sql_lab"}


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


class Dashboard(types.SimpleNamespace):
    pass


class Slice(types.SimpleNamespace):
    pass


class SqlaTable(types.SimpleNamespace):
    pass


def role(name):
    return types.SimpleNamespace(name=name)


AUDIT_DB, CUBE_DB = (types.SimpleNamespace(id=i, database_name=n) for i, n in ((2, "trino_audit"), (1, "cube_sql")))
AUDIT_DATASET, CUBE_DATASET = SqlaTable(database=AUDIT_DB), SqlaTable(database=CUBE_DB)
GUARDED = [
    AUDIT_DATASET,
    Slice(datasource_type="table", datasource_id=2),
    Dashboard(roles=[role("Audit")], slices=[]),
    Dashboard(roles=[], slices=[Slice(datasource_type="table", datasource_id=2)]),
]
OPEN = [
    CUBE_DATASET,
    Slice(datasource_type="table", datasource_id=1),
    Dashboard(roles=[], slices=[Slice(datasource_type="table", datasource_id=1)]),
]


@pytest.mark.parametrize("admin", [True, False])
@pytest.mark.parametrize(("obj", "audit"), [*((o, True) for o in GUARDED), *((o, False) for o in OPEN)])
def test_only_an_admin_writes_audit_objects(superset_config, monkeypatch, obj, audit, admin):
    fake(monkeypatch, "superset", security_manager=types.SimpleNamespace(is_admin=lambda: admin))
    fake(monkeypatch, "superset.connectors.sqla.models", SqlaTable=SqlaTable)
    superset_config.g = types.SimpleNamespace(user=object())
    superset_config.has_request_context = lambda: True
    datasets = {2: AUDIT_DATASET, 1: CUBE_DATASET}
    session = types.SimpleNamespace(new=[obj], dirty=[], get=lambda model, key: datasets[key])
    if audit and not admin:
        with pytest.raises(Forbidden):
            superset_config.guard_audit_objects(session)
    else:
        superset_config.guard_audit_objects(session)
    superset_config.has_request_context = lambda: False  # `superset db upgrade`
    superset_config.guard_audit_objects(session)


@pytest.mark.parametrize(("logged_in", "allowed"), [(7, True), (8, False), (None, False)])
def test_only_the_user_who_started_an_authorization_finishes_it(superset_config, monkeypatch, logged_in, allowed):
    user = types.SimpleNamespace(is_authenticated=logged_in is not None, id=logged_in)
    fake(monkeypatch, "flask_login", current_user=user)
    fake(monkeypatch, "superset.utils.oauth2", decode_oauth2_state=lambda state: {"user_id": 7})
    superset_config.request = types.SimpleNamespace(path="/api/v1/database/oauth2/", args={"state": "signed"})
    if allowed:
        superset_config.refuse_foreign_authorization()
    else:
        with pytest.raises(Forbidden):
            superset_config.refuse_foreign_authorization()


@pytest.fixture
def import_assets(monkeypatch):
    monkeypatch.syspath_prepend(str(CONFIG / "superset"))
    import import_assets

    return import_assets


def pvm(permission, view="x"):
    return types.SimpleNamespace(permission=types.SimpleNamespace(name=permission), view=view)


@pytest.mark.parametrize(("name", "base"), [("Builder", "Alpha"), ("Audit", "Gamma")])
def test_a_limited_role_is_its_base_without_data_access_plus_one_database(import_assets, name, base):
    made = types.SimpleNamespace(permissions=[pvm("database_access", "old")])
    bases = {
        base: types.SimpleNamespace(
            permissions=[pvm("can_read"), pvm("all_database_access"), pvm("all_datasource_access")]
        )
    }
    manager = types.SimpleNamespace(
        add_role=lambda role_name: made,
        find_role=bases.__getitem__,
        add_permission_view_menu=lambda permission, view: pvm(permission, view),
    )
    import_assets.limited_role(manager, name, base, types.SimpleNamespace(perm="one"))
    assert [(p.permission.name, p.view) for p in made.permissions] == [("can_read", "x"), ("database_access", "one")]


def test_an_earlier_admin_is_one_no_more(import_assets):
    def user(name, *roles):
        return types.SimpleNamespace(username=name, roles=[role(r) for r in roles], groups=["planted"])

    users = [
        user("data_engineer", "Admin", "sql_lab"),
        user("planted", "Admin", "Alpha", "custom", "Public"),
        user("auditor", "Audit"),
        user("admin"),
        user("svc-om", "Admin"),
    ]
    public = types.SimpleNamespace(permissions=["can_write Database"])
    manager = types.SimpleNamespace(find_role=lambda name: public if name == "Public" else role(name))
    import_assets.reset_grants(manager, users)
    assert public.permissions == [] and not any(u.groups for u in users)
    assert {u.username: [r.name for r in u.roles] for u in users} == {
        "data_engineer": ["sql_lab"],
        "planted": [],
        "auditor": ["Audit"],
        "admin": ["Admin"],
        "svc-om": ["Alpha"],
    }


def test_the_repo_alone_says_what_is_on_the_audit_side(import_assets):
    files = import_assets.contents(ASSETS, env=dict.fromkeys(import_assets.PLACEHOLDERS, "1"))
    ids = {kind: sorted(import_assets.uuids(files, kind)) for kind in ("datasets", "charts", "dashboards")}
    audit_role = role("Audit")
    owner = [role("data_engineer")]
    ours = SqlaTable(id=1, database_id=2, uuid=load("datasets/trino_audit/audit_events.yaml")["uuid"], owners=owner)
    planted = SqlaTable(id=2, database_id=2, uuid="planted", owners=owner)
    business = SqlaTable(id=3, database_id=1, uuid="business", owners=owner)
    chart = Slice(datasource_type="table", datasource_id=1, owners=owner)
    chart.uuid = load("charts/audit_failures.yaml")["uuid"]
    fake_chart = Slice(datasource_type="table", datasource_id=1, uuid="planted", owners=owner)
    other_chart = Slice(datasource_type="table", datasource_id=3, uuid="business", owners=owner)
    board = Dashboard(
        slug="audit", uuid=load("dashboards/audit.yaml")["uuid"], owners=owner, roles=[role("Gamma")], slices=[chart]
    )
    lookalike = Dashboard(slug="audit-2", uuid="planted", owners=owner, roles=[audit_role], slices=[chart, other_chart])
    database = types.SimpleNamespace(id=2, encrypted_extra='{"oauth2_client_info": {}}', server_cert="cert")
    deleted = []
    import_assets.reset_audit(
        types.SimpleNamespace(delete=deleted.append),
        files,
        database,
        [ours, planted, business],
        [chart, fake_chart, other_chart],
        [board, lookalike],
        audit_role,
    )
    assert len(ids["datasets"]) == 4 and len(ids["charts"]) == 16
    assert database.encrypted_extra is None and database.server_cert is None
    assert deleted == [fake_chart, planted]
    assert (ours.owners, chart.owners, board.owners, board.roles) == ([], [], [], [audit_role])
    assert (
        lookalike.roles == []
        and lookalike.slices == [other_chart]
        and board.slices == [chart]
        and business.owners == owner
        and other_chart.owners == owner
    )
