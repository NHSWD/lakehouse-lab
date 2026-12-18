"""G5 (issue #210, ADR-0008 s3, s4): Cube agent-token wiring, the chat client, per-persona PII rules."""

import json
import re
from pathlib import Path

import pytest

from ai.agent.personas import agent_personas
from governance import rules
from scripts import gen_env

ROOT = Path(__file__).resolve().parents[2]
CUBE = ROOT / "deploy" / "compose" / "cube"
REALM = json.loads((ROOT / "deploy" / "compose" / "keycloak" / "realm.json").read_text())
RULES = json.loads(rules.RULES_PATH.read_text())
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
AGENT_PERSONAS = ("analyst", "regional_analyst", "data_scientist", "business_user")
EXAMPLE = (ROOT / ".env.example").read_text()


def test_cube_wires_the_check_and_the_tag_only_from_the_validated_claim():
    cube = (CUBE / "cube.js").read_text()
    assert "  checkAuth,\n" in cube and 'require("jsonwebtoken")' in cube and "agent_token" not in cube
    tag = 'securityContext?.agent === AGENT ? { source: "cube-rest", headers: { "X-Trino-Client-Tags": AGENT } }'
    assert tag in cube
    assert cube.count("securityContext?.agent") >= 3  # both ids carry the agent, and the driver tag reads it
    service = COMPOSE.split("\n  cube:\n", 1)[1].split("\n  superset", 1)[0]
    assert "AI_AGENT_JWT_SECRET: ${AI_AGENT_JWT_SECRET:?run make env}" in service
    assert "agent_token" not in service


def test_python_agent_personas_match_cube_js():
    cube = (CUBE / "cube.js").read_text()
    not_agent = re.search(r"NOT_AGENT_PERSONAS = \[([^\]]*)\]", cube).group(1)
    not_agent = {p.strip().strip("\"'") for p in not_agent.split(",") if p.strip()}
    env = gen_env.read_values(EXAMPLE)
    cube_side = {p for p in env["CUBE_SQL_PERSONAS"].split(",") if p not in not_agent}
    assert set(agent_personas(env)) == cube_side
    assert tuple(agent_personas(env)) and "auditor" not in cube_side


def test_the_agent_allow_list_matches_the_bi_personas_without_the_engineer_and_the_auditor():
    cube = (CUBE / "cube.js").read_text()
    assert re.search(r'NOT_AGENT_PERSONAS = \["data_engineer"\]', cube)  # the list itself is CUBE_SQL_PERSONAS
    sql_personas = gen_env.read_values(EXAMPLE)["CUBE_SQL_PERSONAS"].split(",")
    assert set(sql_personas) - {"data_engineer"} == set(AGENT_PERSONAS)
    assert set(AGENT_PERSONAS) == set(rules.BI_PERSONAS) - {rules.ENGINEER}
    assert rules.AUDITOR not in AGENT_PERSONAS


def test_chat_client_maps_realm_roles_to_the_agent_personas():
    clients = {c["clientId"]: c for c in REALM["clients"]}
    chat = clients["chat"]
    assert chat["secret"] == "${KEYCLOAK_CLIENT_CHAT_SECRET}" and chat["standardFlowEnabled"]
    assert not chat.get("directAccessGrantsEnabled") and not chat.get("serviceAccountsEnabled")
    assert chat["redirectUris"] == ["http://localhost:${PORT_CHAT}/oauth2callback"]  # Streamlit OIDC, loopback
    (m,) = chat["protocolMappers"]
    assert m["protocolMapper"] == "oidc-usermodel-realm-role-mapper" and m["config"]["claim.name"] == "roles"
    assert all("audience" not in x["protocolMapper"] for x in chat["protocolMappers"])  # never a Trino login
    persona_roles = {r["name"] for r in REALM["roles"]["realm"] if r["name"].startswith("chat-")}
    assert persona_roles == {f"chat-{p}" for p in AGENT_PERSONAS}
    users = {u["username"]: set(u.get("realmRoles", [])) for u in REALM["users"]}
    for p in rules.PERSONAS:  # each persona has its own chat role, and `auditor` and `data_engineer` have none
        assert {r for r in users[p] if r.startswith("chat-")} == ({f"chat-{p}"} if p in AGENT_PERSONAS else set()), p
    assert "KEYCLOAK_CLIENT_CHAT_SECRET: ${KEYCLOAK_CLIENT_CHAT_SECRET:?run make env}" in COMPOSE


def first_match(user: str, schema: str, table: str):
    for r in RULES["tables"]:
        if all(re.fullmatch(r[k], v) for k, v in (("user", user), ("schema", schema), ("table", table))):
            return r
    return None


def pii_columns_seen_by(persona: str) -> dict[str, str] | None:
    """Gold dim_customer PII column -> `raw`, `masked` or `hashed` for a persona; None when it cannot read the table."""
    rule = first_match(persona, "gold", "dim_customer")
    if rule is None or "SELECT" not in rule["privileges"]:
        return None
    masks = {c["name"]: c["mask"] for c in rule.get("columns", [])}
    kind = {}
    for column in rules.pii_tables()["gold.dim_customer"]:
        mask = masks.get(column)
        kind[column] = "raw" if mask is None else "hashed" if "sha256" in mask else "masked"
    return kind


@pytest.mark.parametrize(
    ("persona", "expected"),
    [
        ("analyst", "masked"),
        ("regional_analyst", "masked"),
        ("data_scientist", "hashed"),
        ("business_user", "masked"),  # reads gold with masked PII only (ADR-0007 s3)
        ("auditor", None),  # no gold access at all
    ],
)
def test_per_persona_pii_generated_from_rules_json(persona, expected):
    seen = pii_columns_seen_by(persona)
    if expected is None:
        assert seen is None
    else:
        assert set(seen) == set(rules.pii_tables()["gold.dim_customer"])
        assert set(seen.values()) == {expected}


def test_no_agent_persona_and_no_auditor_ever_sees_raw_pii():
    for persona in (*AGENT_PERSONAS, rules.AUDITOR):
        assert "raw" not in (pii_columns_seen_by(persona) or {}).values(), persona
    assert set(pii_columns_seen_by(rules.ENGINEER).values()) == {"raw"}  # the one persona that is not an agent persona
