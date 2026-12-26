"""Static checks of the identity and access policy (issue #146, ADR-0006 s1, s3). No Docker needed."""

import json
import re
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from governance import apply_realm, check_personas, rules

ROOT = Path(__file__).resolve().parents[2]
REALM = json.loads((ROOT / "deploy" / "config" / "keycloak" / "realm.json").read_text())
RULES = json.loads(rules.RULES_PATH.read_text())


def first_match(user: str, schema: str, table: str):
    """The table rule Trino applies: first match wins, `user` and the names are full-match regexes."""
    for r in RULES["tables"]:
        if all(re.fullmatch(r[k], v) for k, v in (("user", user), ("schema", schema), ("table", table))):
            return r
    return None


def test_checked_in_rules_are_the_generated_ones():
    assert rules.RULES_PATH.read_text() == rules.render(), "run: python3 -m governance.rules"


def test_pii_list_is_the_dbt_meta_tags():
    assert rules.pii_tables() == {
        "silver.customers": ["name", "email", "phone", "address"],
        "gold.dim_customer": ["name", "email", "phone", "address"],
    }
    assert set(rules.MASKS) >= {c for cols in rules.pii_tables().values() for c in cols}


def test_no_rule_hard_codes_the_catalog_name():
    assert all("catalog" not in r for k in ("schemas", "tables") for r in RULES[k])


@pytest.mark.parametrize(
    ("user", "schema", "table", "masked", "filtered"),
    [
        ("data_engineer", "bronze", "customers", False, False),
        ("data_engineer", "silver", "customers", False, False),
        ("analyst", "silver", "customers", True, False),
        ("analyst", "gold", "dim_customer", True, False),
        ("regional_analyst", "silver", "customers", True, True),
        ("regional_analyst", "gold", "dim_customer", True, True),
        ("data_scientist", "gold", "dim_customer", True, False),
        ("analyst", "gold", "fct_order_items", False, False),
        ("data_scientist", "gold", "daily_revenue", False, False),
    ],
)
def test_grants_masks_and_filters(user, schema, table, masked, filtered):
    rule = first_match(user, schema, table)
    assert rule and "SELECT" in rule["privileges"]
    assert bool(rule.get("columns")) is masked
    assert bool(rule.get("filter")) is filtered


@pytest.mark.parametrize(
    ("user", "schema"),
    [
        ("analyst", "bronze"),
        ("regional_analyst", "bronze"),
        ("data_scientist", "silver"),
        ("data_scientist", "bronze"),
        ("auditor", "silver"),
        ("auditor", "gold"),
        ("ai-agent", "silver"),
        ("ai-agent", "gold"),
    ],
)
def test_no_rule_means_denied(user, schema):
    assert first_match(user, schema, "customers") is None


def test_only_the_engineer_and_unknown_users_write():
    for persona in (*rules.PERSONAS[1:], rules.AGENT):
        for schema in ("silver", "gold"):
            rule = first_match(persona, schema, "x")
            assert rule is None or rule["privileges"] == ["SELECT"], (persona, schema)
    assert first_match("data_engineer", "bronze", "x")["privileges"][-1] == "OWNERSHIP"
    assert first_match("auditor", "audit", "events")["privileges"] == ["SELECT"]


def test_hashed_columns_are_type_stable_and_joinable():
    sci = first_match("data_scientist", "gold", "dim_customer")
    assert {c["name"] for c in sci["columns"]} == {"name", "email", "phone", "address"}
    assert all(c["mask"] == rules.hashed(c["name"]) for c in sci["columns"])
    assert all(c["mask"].startswith("CAST(") and c["mask"].endswith("AS varchar)") for c in sci["columns"])


def test_impersonation_is_the_agent_as_analyst_and_cube_as_a_bi_persona_only():
    agent, cube = RULES["impersonation"]
    assert agent == {"original_user": "ai-agent", "new_user": "analyst"}
    assert cube["original_user"] == "service-account-svc-cube"
    assert set(cube["new_user"].split("|")) == set(rules.BI_PERSONAS)
    assert rules.AUDITOR not in rules.BI_PERSONAS  # the auditor reads the audit log, never through Cube
    assert len(RULES["impersonation"]) == 2


def test_cube_personas_in_env_example_are_the_bi_personas():
    example = (ROOT / ".env.example").read_text()
    listed = re.search(r"^CUBE_SQL_PERSONAS=(.+)$", example, re.M).group(1).split(",")
    assert set(listed) == set(rules.BI_PERSONAS)


def test_svc_cube_has_no_grants_of_its_own():
    svc = "service-account-svc-cube"
    for schema, table in (("gold", "fct_order_items"), ("silver", "customers"), ("bronze", "x"), ("audit", "events")):
        rule = first_match(svc, schema, table)
        assert rule is None or rule["privileges"] == [], (schema, table)
    assert not any(re.fullmatch(c["user"], svc) for c in RULES["catalogs"])
    assert not any(re.fullmatch(s["user"], svc) for s in RULES["schemas"] if s.get("owner"))


def test_business_user_reads_gold_with_masked_pii_and_nothing_else():
    dim = first_match("business_user", "gold", "dim_customer")
    assert dim["privileges"] == ["SELECT"] and {c["name"] for c in dim["columns"]} == {
        "name",
        "email",
        "phone",
        "address",
    }
    assert dim["columns"] == first_match("analyst", "gold", "dim_customer")["columns"]  # masked like the analyst
    assert first_match("business_user", "gold", "fct_order_items")["privileges"] == ["SELECT"]
    for schema, table in (
        ("silver", "customers"),
        ("bronze", "x"),
        ("audit", "events"),
        ("gold", "dim_customer$files"),
    ):
        rule = first_match("business_user", schema, table)
        assert rule is None or rule["privileges"] == [], (schema, table)
    assert not any(re.fullmatch(s["user"], "business_user") for s in RULES["schemas"] if s.get("owner"))
    assert not RULES["impersonation"] or all(r["original_user"] != "business_user" for r in RULES["impersonation"])


def test_business_user_cannot_reach_trino_directly_only_through_cube():
    """ADR-0007 s4, decided in G4: Trino's user mapping refuses the principal; svc-cube acting as it is another."""
    config = (ROOT / "deploy" / "config" / "trino" / "config.properties").read_text()
    pattern = re.search(r"^http-server\.authentication\.oauth2\.user-mapping\.pattern=(.+)$", config, re.M).group(1)
    assert re.fullmatch(pattern, "business_user") is None
    for allowed in ("analyst", "data_engineer", "service-account-svc-cube", "business_user2", "ai-agent"):
        assert re.fullmatch(pattern, allowed), allowed
    assert pattern == f"(?!{rules.BUSINESS}$)(.*)"
    # the Keycloak side does not stand in for it: every Trino-facing client keeps the hard-coded audience
    clients = {c["clientId"]: c for c in REALM["clients"]}
    for cid in ("superset", "grafana"):  # their tokens carry roles only; no Trino audience, no direct grant
        assert all("audience" not in m["protocolMapper"] for m in clients[cid]["protocolMappers"])
        assert not clients[cid].get("directAccessGrantsEnabled")


def test_bi_clients_and_app_roles():
    clients = {c["clientId"]: c for c in REALM["clients"]}
    assert "svc-superset" not in clients  # ADR-0007 s2: path (a) needs no Superset service account
    for cid, secret, claim in (
        ("superset", "KEYCLOAK_CLIENT_SUPERSET_SECRET", "groups"),
        ("grafana", "KEYCLOAK_CLIENT_GRAFANA_SECRET", "roles"),
    ):
        c = clients[cid]
        assert c["secret"] == "${" + secret + "}" and c["standardFlowEnabled"]
        assert not c.get("serviceAccountsEnabled")
        (m,) = c["protocolMappers"]
        assert m["protocolMapper"] == "oidc-usermodel-realm-role-mapper" and m["config"]["claim.name"] == claim
        assert m["config"]["userinfo.token.claim"] == "true" and m["config"]["multivalued"] == "true"
    cube = clients["svc-cube"]
    assert (
        cube["serviceAccountsEnabled"]
        and not cube["standardFlowEnabled"]
        and cube["secret"] == "${KEYCLOAK_SVC_CUBE_SECRET}"
    )
    (aud,) = cube["protocolMappers"]
    assert aud["config"]["included.client.audience"] == "trino"
    users = {u["username"]: u for u in REALM["users"]}
    roles = {u: {r for r in users[u].get("realmRoles", []) if not r.startswith("chat-")} for u in rules.PERSONAS}
    assert roles["business_user"] == {"superset-gamma"}  # no Grafana, no Trino
    assert roles["auditor"] == {"grafana-viewer", "superset-audit"}  # Superset: the audit dashboard only
    engineer = {"data_engineer", "superset-alpha", "superset-sqllab", "grafana-admin", "polaris-service_admin"}
    assert roles["data_engineer"] == engineer
    assert "polaris-data_scientist_role" in roles["data_scientist"]  # the Polaris Console (ADR-0016)
    assert not [r for p in ("analyst", "regional_analyst", "auditor") for r in roles[p] if r.startswith("polaris-")]
    assert all("superset-alpha" in roles[p] for p in ("analyst", "regional_analyst", "data_scientist"))
    app_roles = {r["name"] for r in REALM["roles"]["realm"]} - {f"chat-{p}" for p in rules.PERSONAS}  # test_agent_token
    assert app_roles == set().union(*roles.values())


def test_openmetadata_sign_in_and_its_headless_admin():
    """Issue #260: accounts are named after preferred_username, and the only OM admin is the svc-om-ingest account."""
    clients = {c["clientId"]: c for c in REALM["clients"]}
    assert not clients["openmetadata"]["publicClient"] and not clients["openmetadata"]["directAccessGrantsEnabled"]
    svc = clients["svc-om-ingest"]
    assert svc["serviceAccountsEnabled"] and not svc["standardFlowEnabled"]
    assert "email" not in svc["defaultClientScopes"]  # OpenMetadata refuses email_verified=false
    # without a user entry, apply_realm.py's overwrite leaves the client with no service account
    assert any(u.get("serviceAccountClientId") == "svc-om-ingest" for u in REALM["users"])
    # OpenMetadata refuses a token whose audience is not its own client
    assert [m["config"]["included.client.audience"] for m in svc["protocolMappers"]] == ["openmetadata"]
    chart = (ROOT / "deploy" / "k8s" / "governance" / "values.yaml").read_text()
    assert "initialAdmins: [service-account-svc-om-ingest]" in chart
    assert "jwtPrincipalClaims: [preferred_username]" in chart


def test_only_data_engineer_holds_the_role_the_proxies_admit():
    assert "data_engineer" in [r["name"] for r in REALM["roles"]["realm"]]
    assert [u["username"] for u in REALM["users"] if "data_engineer" in u.get("realmRoles", [])] == ["data_engineer"]


def test_apply_realm_never_recreates_an_existing_persona_or_role(monkeypatch):
    sent = {}

    def call(url, data=None, headers=None, method=None):
        path = url.removeprefix("admin/")
        if data is not None:
            sent[path] = json.loads(data)
            return None
        if path.startswith("users?"):
            return [{"id": "1"}] if path.startswith("users?username=data_engineer&") else []
        return [{"name": "superset-alpha"}] if path == "roles" else {"name": path.removeprefix("roles/")}

    monkeypatch.setattr(apply_realm, "call", call)
    apply_realm.apply("admin", REALM, {})
    # the realm's own settings, which a partial import does not take
    settings = sent["admin"]
    assert settings["ssoSessionIdleTimeout"] == REALM["ssoSessionIdleTimeout"]
    assert not {"roles", "clients", "users"} & set(settings)
    imported = sent["partialImport"]
    roles = [r["name"] for r in imported["roles"]["realm"]]
    assert "data_engineer" in roles and "superset-alpha" not in roles
    users = [u["username"] for u in imported["users"]]
    assert "data_engineer" not in users and {"analyst", "service-account-svc-dbt"} <= set(users)
    assert {"name": "data_engineer"} in sent["users/1/role-mappings/realm"]
    assert sent["users/1/reset-password"]["type"] == "password"


def test_realm_has_the_six_personas_and_the_agent():
    users = {u["username"]: u for u in REALM["users"]}
    names = ("dbt", "dagster", "e2e", "notebooks", "audit-writer", "cube", "prom", "exporter", "om-ingest")
    svc = {f"service-account-svc-{n}" for n in names}
    assert set(users) == {*rules.PERSONAS, rules.AGENT, *svc}
    for persona in rules.PERSONAS:
        # never a literal secret, and one password per persona (no shared secret on the public lakehouse-cli client)
        assert users[persona]["credentials"][0]["value"] == "${KEYCLOAK_PERSONA_PASSWORD_" + persona.upper() + "}"
    assert users[rules.AGENT]["serviceAccountClientId"] == "ai-agent" and "credentials" not in users[rules.AGENT]
    clients = {c["clientId"]: c for c in REALM["clients"]}
    assert (
        clients["ai-agent"]["serviceAccountsEnabled"] and clients["ai-agent"]["secret"] == "${KEYCLOAK_AI_AGENT_SECRET}"
    )
    assert not clients["ai-agent"]["standardFlowEnabled"]
    assert {"trino", "oauth2-proxy-dagster", "oauth2-proxy-jupyter", "lakehouse-cli"} <= set(clients)


def test_every_trino_client_gets_the_trino_audience_and_no_account_audience_is_accepted():
    clients = {c["clientId"]: c for c in REALM["clients"]}
    services = tuple(f"svc-{n}" for n in ("dbt", "dagster", "e2e", "notebooks", "cube", "prom", "exporter"))
    for cid in ("trino", "lakehouse-cli", "ai-agent", *services):
        (mapper,) = clients[cid]["protocolMappers"]
        assert mapper["protocolMapper"] == "oidc-audience-mapper"
        assert mapper["config"]["included.client.audience"] == "trino"
        assert mapper["config"]["access.token.claim"] == "true"
    config = (ROOT / "deploy" / "config" / "trino" / "config.properties").read_text()
    assert "additional-audiences" not in config and "oauth2.client-id=trino" in config


def test_only_svc_prom_reads_system_information_and_nothing_else():
    assert RULES["system_information"] == [{"user": rules.SVC_PROM, "allow": ["read"]}]
    data_rules = [r for key in ("catalogs", "schemas", "tables") for r in RULES[key]]
    assert not any(rules.SVC_PROM in str(r.get("user")) for r in data_rules)


def test_region_filter_covers_exactly_the_customer_tables():
    # the customer tables filter on address, the two gold facts on their customer_country column
    filtered = {(r["schema"], r["table"]) for r in RULES["tables"] if "filter" in r}
    assert filtered == {
        ("silver", "customers"),
        ("gold", "dim_customer"),
        ("gold", "fct_order_items"),
        ("gold", "fct_page_views"),
    }
    assert {r["user"] for r in RULES["tables"] if "filter" in r} == {rules.REGIONAL}


def test_service_accounts_exist_and_have_only_their_grants():
    clients = {c["clientId"]: c for c in REALM["clients"]}
    for svc in ("svc-dbt", "svc-dagster", "svc-e2e", "svc-notebooks"):
        c = clients[svc]
        assert c["serviceAccountsEnabled"] and c["secret"] == f"${{KEYCLOAK_{svc.upper().replace('-', '_')}_SECRET}}"
    assert first_match("service-account-svc-dbt", "bronze", "x")["privileges"][-1] == "OWNERSHIP"
    notebooks = "service-account-svc-notebooks"
    assert first_match(notebooks, "gold", "fct_order_items")["privileges"] == ["SELECT"]
    assert first_match(notebooks, "silver", "customers") is None and first_match(notebooks, "bronze", "x") is None
    assert first_match("somebody-else", "gold", "x") is None  # no legacy full-access rule
    assert first_match("dbt", "silver", "x") is None


class _Trino(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        _Trino.seen.append(
            (self.headers["Authorization"], self.headers.get("X-Trino-User"), self.rfile.read(8).decode())
        )
        self._send({"nextUri": f"http://127.0.0.1:{self.server.server_port}/next", "data": [[1]]})

    def do_GET(self):
        self._send({"data": [[2]]} if self.path == "/next" else {"error": {"message": "Access Denied: nope"}})

    def _send(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args):
        pass


def test_statement_follows_next_uri_and_sends_the_identity():
    srv = HTTPServer(("127.0.0.1", 0), _Trino)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        base = f"http://127.0.0.1:{srv.server_port}"
        rows = check_personas.statement(base, "SELECT 1", "tok", user="analyst")
        assert rows == [[1], [2]]
        assert _Trino.seen == [("Bearer tok", "analyst", "SELECT 1")]
    finally:
        srv.shutdown()


def test_iceberg_metadata_tables_bypass_no_mask_or_filter():
    """`customers$files` exposes raw column bounds: only the engineer and the writers may read `$` tables."""
    for user in (
        "analyst",
        "regional_analyst",
        "data_scientist",
        "auditor",
        "ai-agent",
        "service-account-svc-notebooks",
    ):
        for schema, table in (
            ("silver", "customers$files"),
            ("gold", "dim_customer$files"),
            ("gold", "dim_date$snapshots"),
        ):
            rule = first_match(user, schema, table)
            assert rule is None or rule["privileges"] == [], (user, table)
    for user in ("data_engineer", "service-account-svc-dbt", "service-account-svc-dagster"):
        assert "SELECT" in first_match(user, "silver", "customers$files")["privileges"]


def test_fact_country_filter_stays_in_sync_with_the_address_filter_and_dbt():
    import re

    cities = rules.REGION_CITIES
    by_table = {r["table"]: r["filter"] for r in RULES["tables"] if r["user"] == rules.REGIONAL and "filter" in r}
    addr = re.search(r", \(([^)]+)\) \[0-9\]", by_table["dim_customer"]).group(1).split("|")
    for fact in rules.FACT_TABLES:
        assert re.findall(r"'(\w+)'", by_table[fact]) == list(cities) == addr
    project = (ROOT / "transform" / "dbt_project.yml").read_text()
    assert re.search(r"region_cities: \[(.+)\]", project).group(1).split(", ") == list(cities)
    macro = (ROOT / "transform" / "macros" / "customer_key.sql").read_text()
    assert "as customer_country" in macro
    gold = (ROOT / "transform" / "models" / "gold" / "schema.yml").read_text()
    for fact in rules.FACT_TABLES:
        assert "name: customer_country\n        data_type: varchar" in gold.split(f"name: {fact}\n")[1]


def test_the_exporter_reads_only_iceberg_metadata_and_never_data_values():
    svc = rules.SVC_EXPORTER
    for schema in ("bronze", "silver", "gold"):
        assert first_match(svc, schema, "customers$snapshots")["privileges"] == ["SELECT"]
        files = first_match(svc, schema, "customers$files")
        assert files["privileges"] == ["SELECT"]
        assert {c["name"] for c in files["columns"] if c["allow"] is False} == set(rules.FILES_VALUE_COLUMNS)
        for table in ("customers", "customers$partitions", "customers$history", "dim_customer"):
            rule = first_match(svc, schema, table)
            assert rule is None or rule["privileges"] == [], (schema, table)
    assert first_match(svc, "audit", "access_log$files")["privileges"] == []
    assert [c["allow"] for c in RULES["catalogs"] if re.fullmatch(c["user"], svc)] == ["read-only"]
    assert not any(re.fullmatch(r["user"], svc) for r in RULES["schemas"] if r.get("owner"))
