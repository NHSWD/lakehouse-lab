"""G5 (issue #210, ADR-0008 s3, s4): Cube agent-token validation, the chat client, per-persona PII rules. Needs node."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from governance import rules

ROOT = Path(__file__).resolve().parents[2]
CUBE = ROOT / "deploy" / "compose" / "cube"
REALM = json.loads((ROOT / "deploy" / "compose" / "keycloak" / "realm.json").read_text())
RULES = json.loads(rules.RULES_PATH.read_text())
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
AGENT_PERSONAS = ("analyst", "regional_analyst", "data_scientist", "business_user")
NODE = shutil.which("node")

# A throwaway script: signs tokens like the chat will, runs checkAuth and prints the security context or the error.
DRIVER = r"""
const crypto = require("crypto");
const { checkAuth } = require(process.argv[1] + "/agent_token.js");
const b = (o) => Buffer.from(JSON.stringify(o)).toString("base64url");
const sign = (payload, secret, alg = "HS256") => {
  const head = b({ alg, typ: "JWT" }), body = b(payload);
  const sig = alg === "none" ? "" : crypto.createHmac("sha256", secret).update(`${head}.${body}`).digest("base64url");
  return `${head}.${body}.${sig}`;
};
const now = 1_000_000;
const env = { AI_AGENT_JWT_SECRET: "agent-secret", CUBEJS_API_SECRET: "api-secret" };
const cases = JSON.parse(process.argv[2]);
const out = cases.map(({ payload, secret, alg }) => {
  const req = {};
  try { checkAuth(req, sign(payload, secret, alg), env, now); return { ok: req.securityContext }; }
  catch (e) { return { error: e.message }; }
});
console.log(JSON.stringify(out));
"""


def run(*cases):
    """cases: (payload, secret[, alg]) -> list of {ok: context} or {error: message}."""
    spec = [{"payload": c[0], "secret": c[1], "alg": c[2] if len(c) > 2 else "HS256"} for c in cases]
    res = subprocess.run([NODE, "-e", DRIVER, str(CUBE), json.dumps(spec)], capture_output=True, text=True, check=True)
    return json.loads(res.stdout)


def agent(user, **claims):
    return {"user": user, "agent": "ai-agent", "iat": 1_000_000, "exp": 1_000_000 + 300} | claims


@pytest.mark.skipif(NODE is None, reason="node is not installed")
class TestCubeAgentToken:
    def test_allowed_personas_get_the_agent_context(self):
        results = run(*[(agent(p), "agent-secret") for p in AGENT_PERSONAS])
        assert results == [{"ok": {"user": p, "agent": "ai-agent"}} for p in AGENT_PERSONAS]

    @pytest.mark.parametrize("persona", ["auditor", "data_engineer", "svc-cube", "mallory", ""])
    def test_auditor_and_unknown_personas_are_refused(self, persona):
        (res,) = run((agent(persona), "agent-secret"))
        assert "persona not allowed" in res["error"]

    def test_the_agent_claim_needs_the_agent_secret(self):
        forged, wrong_agent_value = run(
            (agent("analyst"), "api-secret"),  # the Cube API secret cannot mint an agent
            (agent("analyst", agent="chat"), "agent-secret"),
        )
        assert "agent claim without the agent secret" in forged["error"]
        assert "not an agent token" in wrong_agent_value["error"]

    def test_wrong_secret_expiry_lifetime_algorithm(self):
        results = run(
            (agent("analyst"), "other-secret"),
            (agent("analyst", exp=999_999), "agent-secret"),  # expired
            ({k: v for k, v in agent("analyst").items() if k != "exp"}, "agent-secret"),  # no exp
            (agent("analyst", exp=1_000_000 + 301), "agent-secret"),  # lives longer than 5 minutes
            (agent("analyst"), "", "none"),  # alg none
        )
        errors = [r.get("error", "") for r in results]
        assert "no signing secret" not in " ".join(errors)
        assert all(errors), results
        assert "expired" in errors[1] and "expired or without exp" in errors[2]
        assert "too long" in errors[3] and "unsupported algorithm" in errors[4]

    def test_other_rest_tokens_keep_working_with_the_api_secret(self):
        (res,) = run(({"user": "analyst"}, "api-secret"))  # no exp, as before G5
        assert res == {"ok": {"user": "analyst"}}


def test_cube_wires_the_check_and_the_tag_only_from_the_validated_claim():
    cube = (CUBE / "cube.js").read_text()
    assert "checkAuth," in cube and 'require("./agent_token")' in cube
    tag = 'securityContext?.agent === AGENT ? { source: "cube-rest", headers: { "X-Trino-Client-Tags": AGENT } }'
    assert tag in cube
    assert cube.count("securityContext?.agent") >= 3  # both ids carry the agent, and the driver tag reads it
    service = COMPOSE.split("\n  cube:\n", 1)[1].split("\n  superset", 1)[0]
    assert "AI_AGENT_JWT_SECRET: ${AI_AGENT_JWT_SECRET:?run make env}" in service
    assert "./cube/agent_token.js:/cube/conf/agent_token.js:ro" in service


def test_the_agent_allow_list_matches_the_bi_personas_without_the_engineer_and_the_auditor():
    js = (CUBE / "agent_token.js").read_text()
    listed = re.search(r"AGENT_PERSONAS = \[(.+?)\]", js).group(1)
    assert tuple(re.findall(r'"(\w+)"', listed)) == AGENT_PERSONAS
    assert set(AGENT_PERSONAS) == set(rules.BI_PERSONAS) - {rules.ENGINEER}
    assert rules.AUDITOR not in AGENT_PERSONAS


def test_chat_client_maps_realm_roles_to_the_agent_personas():
    clients = {c["clientId"]: c for c in REALM["clients"]}
    chat = clients["chat"]
    assert chat["secret"] == "${KEYCLOAK_CLIENT_CHAT_SECRET}" and chat["standardFlowEnabled"]
    assert not chat.get("directAccessGrantsEnabled") and not chat.get("serviceAccountsEnabled")
    assert chat["redirectUris"] == ["http://localhost:${PORT_CHAT}/*"]  # loopback only, like the published port
    (m,) = chat["protocolMappers"]
    assert m["protocolMapper"] == "oidc-usermodel-realm-role-mapper" and m["config"]["claim.name"] == "groups"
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
