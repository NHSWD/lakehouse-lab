"""dbt model contracts on gold (issue #148, ADR-0006 s6) and its dbt connection. No Docker needed."""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
GOLD = (ROOT / "transform" / "models" / "gold" / "schema.yml").read_text()


def test_every_gold_model_enforces_a_contract_with_typed_columns():
    models = re.split(r"(?m)^  - name: ", GOLD.split("\nmodels:\n", 1)[1])[1:]
    assert len(models) == 6
    for m in models:
        assert "contract: {enforced: true}" in m, m.splitlines()[0]
        names = re.findall(r"(?m)^      - name: (\S+)$", m)
        types = re.findall(r"(?m)^        data_type: \S.*$", m)
        assert names and len(names) == len(types), m.splitlines()[0]


def test_dbt_profile_uses_the_service_account():
    profile = (ROOT / "transform" / "profiles.yml").read_text()
    assert "TRINO_JWT" in profile and "method: jwt" in profile and "http_scheme: https" in profile
    assert "password" not in profile and "secret" not in profile.lower().replace("no secrets", "")


def test_dagster_gets_the_dbt_token_before_every_build():
    src = (ROOT / "orchestration" / "definitions.py").read_text()
    assert src.index("trino_auth.dbt_env()") < src.index('dbt.cli(["build"]')


def test_trino_auth_helper_gives_dbt_a_jwt(monkeypatch):
    from orchestration import trino_auth

    env = {"KEYCLOAK_TOKEN_URL": "http://x", "KEYCLOAK_SVC_DBT_SECRET": "s"}
    monkeypatch.setattr(trino_auth, "service_token", lambda client, e: f"token-of-{client}")
    assert trino_auth.dbt_env(env) == {
        "TRINO_JWT": "token-of-svc-dbt",
        "TRINO_DBT_USER": "service-account-svc-dbt",
    }


def test_failing_dbt_tests_are_blocking_asset_checks_in_dagster():
    """dagster-dbt turns severity-error dbt tests into blocking checks (checked live in the code location)."""
    assert "severity: warn" not in GOLD and "severity: warn" not in (ROOT / "transform" / "dbt_project.yml").read_text()
    assert "@dbt_assets" in (ROOT / "orchestration" / "definitions.py").read_text()
