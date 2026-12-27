import base64
import re
import stat
from pathlib import Path

import pytest

from scripts import gen_env, labconfig

ROOT = Path(__file__).resolve().parents[2]
NAMES = [
    "POSTGRES_PASSWORD",
    "POLARIS_DB_PASSWORD",
    "DAGSTER_DB_PASSWORD",
    "POLARIS_ROOT_CLIENT_ID",
    "POLARIS_ROOT_CLIENT_SECRET",
    "POLARIS_PIPELINE_CLIENT_ID",
    "POLARIS_PIPELINE_CLIENT_SECRET",
    "S3_ADMIN_ACCESS_KEY",
    "S3_ADMIN_SECRET_KEY",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
    "JUPYTER_TOKEN",
    "SPARK_CONNECT_TOKEN",
    "DAGSTER_PROXY_PASSWORD",
    "OPENSEARCH_PASSWORD",
    "REDPANDA_PASSWORD",
    "KEYCLOAK_DB_PASSWORD",
    "OPENMETADATA_DB_PASSWORD",
    "OPENMETADATA_FERNET_KEY",
    "KEYCLOAK_CLIENT_OPENMETADATA_SECRET",
    "KEYCLOAK_SVC_OM_INGEST_SECRET",
    "KEYCLOAK_ADMIN_PASSWORD",
    "KEYCLOAK_CLIENT_TRINO_SECRET",
    "KEYCLOAK_CLIENT_DAGSTER_PROXY_SECRET",
    "KEYCLOAK_CLIENT_JUPYTER_PROXY_SECRET",
    "OAUTH2_PROXY_DAGSTER_COOKIE_SECRET",
    "OAUTH2_PROXY_JUPYTER_COOKIE_SECRET",
    "KEYCLOAK_CLIENT_PORTAL_PROXY_SECRET",
    "OAUTH2_PROXY_PORTAL_COOKIE_SECRET",
    "KEYCLOAK_CLIENT_FLIPT_PROXY_SECRET",
    "OAUTH2_PROXY_FLIPT_COOKIE_SECRET",
    "FLIPT_API_TOKEN",
    "TRINO_SHARED_SECRET",
    "KEYCLOAK_PERSONA_PASSWORD_DATA_ENGINEER",
    "KEYCLOAK_PERSONA_PASSWORD_ANALYST",
    "KEYCLOAK_PERSONA_PASSWORD_REGIONAL_ANALYST",
    "KEYCLOAK_PERSONA_PASSWORD_DATA_SCIENTIST",
    "KEYCLOAK_PERSONA_PASSWORD_AUDITOR",
    "KEYCLOAK_AI_AGENT_SECRET",
    "POLARIS_DATA_SCIENTIST_CLIENT_ID",
    "POLARIS_DATA_SCIENTIST_CLIENT_SECRET",
    "KEYCLOAK_SVC_DBT_SECRET",
    "KEYCLOAK_SVC_DAGSTER_SECRET",
    "KEYCLOAK_SVC_E2E_SECRET",
    "KEYCLOAK_SVC_NOTEBOOKS_SECRET",
    "KEYCLOAK_SVC_AUDIT_WRITER_SECRET",
    "AUDIT_INGEST_TOKEN",
    "SUPERSET_DB_PASSWORD",
    "SUPERSET_SECRET_KEY",
    "SUPERSET_ADMIN_PASSWORD",
    "CUBE_API_SECRET",
    "CUBE_SQL_PASSWORD",
    "EXPORTER_DB_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    "KEYCLOAK_PERSONA_PASSWORD_BUSINESS_USER",
    "KEYCLOAK_CLIENT_SUPERSET_SECRET",
    "KEYCLOAK_CLIENT_GRAFANA_SECRET",
    "KEYCLOAK_SVC_CUBE_SECRET",
    "KEYCLOAK_SVC_PROM_SECRET",
    "KEYCLOAK_SVC_EXPORTER_SECRET",
    "SUPERSET_OM_PASSWORD",
    "RAG_DB_PASSWORD",
    "AI_AGENT_JWT_SECRET",
    "KEYCLOAK_CLIENT_CHAT_SECRET",
]


DECLARED = labconfig.read_secrets(ROOT)
ADDED = [name for name, entry in DECLARED.items() if entry["add_to_existing"]]
LENGTHS = {"password": 48, "id": 20, "cookie": 32, "fernet": 44}


def test_a_new_env_gets_the_adr_contract_of_names():
    new = [name for name, entry in DECLARED.items() if entry["new_env"]]
    assert new == NAMES + ["LANGSMITH_API_KEY"]  # ADR-0003 s4, 0005 s7 and the user's own key


def test_example_lists_no_names():
    assert not gen_env.read_values((ROOT / ".env.example").read_text())


@pytest.mark.parametrize("name", NAMES)
def test_each_secret_keeps_its_format(name):
    kind = DECLARED[name]["kind"]
    expected = (
        "fernet"
        if name.endswith("FERNET_KEY")
        else "cookie"
        if name.endswith("COOKIE_SECRET")
        else "id"
        if name.endswith(("CLIENT_ID", "ACCESS_KEY"))
        else "password"
    )
    assert kind == expected
    value = gen_env.random_value(kind)
    assert len(value) == LENGTHS[kind]
    assert kind == "fernet" or re.fullmatch(r"[0-9a-f]+", value)


def test_creates_0600_with_secrets_only_and_never_overwrites(tmp_path, capsys):
    env = tmp_path / ".env"
    assert gen_env.main(["--env", str(env)]) == 0
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    values = gen_env.read_values(env.read_text())
    assert list(values) == NAMES + ["LANGSMITH_API_KEY"] and values["LANGSMITH_API_KEY"] == ""
    assert [len(values[n]) for n in NAMES] == [LENGTHS[DECLARED[n]["kind"]] for n in NAMES]
    assert len({values[n] for n in NAMES}) == len(NAMES)
    assert not any(values[n] in capsys.readouterr().out for n in NAMES)
    before = env.read_text()
    assert gen_env.main(["--env", str(env)]) == 0
    assert env.read_text() == before
    assert "left untouched" in capsys.readouterr().out


def test_lines_that_are_not_secrets_are_reported_by_name_and_kept(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_text("POSTGRES_PASSWORD=keep\n")
    assert gen_env.main(["--env", str(env)]) == 0  # adds the late secrets
    with open(env, "a") as f:
        f.write("PORT_TRINO=8090\nPORT_SUPERSET=9999\nSPARK_REMOTE=sc://spark:15002\nS3_REGION=eu-north-9\n")
    before = env.read_text()
    capsys.readouterr()
    assert gen_env.main(["--env", str(env)]) == 0
    out = capsys.readouterr().out
    assert env.read_text() == before
    assert "not secrets, remove these lines (make up refuses them): " in out
    assert all(name in out for name in ("PORT_TRINO", "PORT_SUPERSET", "SPARK_REMOTE", "S3_REGION"))
    assert not any(v in out for v in ("8090", "9999", "sc://", "eu-north-9", "keep"))


@pytest.mark.parametrize("old", ["POSTGRES_PASSWORD=keep\n", "POSTGRES_PASSWORD=keep\nJUPYTER_TOKEN=\n"])
def test_existing_env_gets_a_jupyter_token_once_and_no_other_secret(tmp_path, capsys, old):
    env = tmp_path / ".env"
    env.write_text(old)
    assert gen_env.main(["--env", str(env)]) == 0
    values = gen_env.read_values(env.read_text())
    assert re.fullmatch(r"[0-9a-f]{48}", values["JUPYTER_TOKEN"])
    assert values["POSTGRES_PASSWORD"] == "keep" and "S3_SECRET_KEY" not in values
    assert set(values) == {"POSTGRES_PASSWORD", *ADDED}  # governance secrets (ADR-0006) are added too
    assert all(values[name] for name in ADDED)
    assert len(values["OAUTH2_PROXY_DAGSTER_COOKIE_SECRET"]) == 32  # oauth2-proxy: 16, 24 or 32 bytes
    assert values["JUPYTER_TOKEN"] not in capsys.readouterr().out
    before = env.read_text()
    assert gen_env.main(["--env", str(env)]) == 0
    assert env.read_text() == before


def test_the_openmetadata_fernet_key_is_32_random_bytes_in_base64url():
    """#325: not the chart's public default. OpenMetadata builds a Fernet key from it, which takes exactly 32 bytes."""
    a, b = (gen_env.random_value("fernet") for _ in range(2))
    assert a != b and re.fullmatch(r"[A-Za-z0-9_-]{43}=", a)
    assert len(base64.urlsafe_b64decode(a)) == 32


def test_gitignore_covers_env():
    assert re.search(r"^\.env$", (ROOT / ".gitignore").read_text(), re.M)
    assert re.search(r"^deploy/config/tls/$", (ROOT / ".gitignore").read_text(), re.M)


HARD_CODED = re.compile(
    r"seaweedfs-s3:8333|polaris:8181"  # endpoints
    r"|\blakehouse\b(?![-/])"  # catalog name (`lakehouse-lab` and the `lakehouse/` image prefix are other names)
    r"|(?<!\$)(?<!\$\{)\bPOLARIS\b(?!=)"  # realm (`POLARIS=` and `$POLARIS` are the shell variable for the URL)
    r"|(?<![.\w])(landing|warehouse)\b"  # bucket names (the Trino property key `.warehouse=` is exempt)
    r"|\bpipeline\b"  # principal name
)
# Uses of those words that are not the configured value
NOT_A_SETTING = re.compile(
    r"^name: lakehouse$"  # Compose project
    r'|^COMPOSE_PROJECT = "lakehouse"'  # doctor's copy of the Compose project
    r"|^node\.environment=lakehouse$"  # Trino node environment
    r'|"identities":\[\{"name":"lakehouse"'  # SeaweedFS S3 identity
    r"|\bpipeline (principal|credentials)\b"  # log messages
)


def is_hard_coded(line: str) -> bool:
    return not line.lstrip().startswith("#") and bool(HARD_CODED.search(NOT_A_SETTING.sub("", line)))


@pytest.mark.parametrize(
    "line",
    [
        "warehouse=lakehouse",
        "iceberg.rest-catalog.warehouse=lakehouse",
        'CAT="lakehouse"',
        "SELECT * FROM lakehouse.bronze.orders",
        'curl -H "Polaris-Realm: POLARIS" "$URL"',
        "realm=POLARIS",
        "REALM=${POLARIS_REALM:-POLARIS}",
        """api POST /principals '{"principal":{"name":"pipeline"}}'""",
        r'body="{\"name\":\"pipeline\"}"',
        "PRINCIPAL=pipeline",
        "api PUT /principals/pipeline/principal-roles",
    ],
)
def test_guard_catches_a_hard_coded_value(line):
    assert is_hard_coded(line)


@pytest.mark.parametrize(
    "line",
    [
        'POLARIS="${POLARIS_URL:?}"',
        "$C.uri $POLARIS/api/catalog",
        "uri=${POLARIS}/api/catalog",
        "name: lakehouse",
        "    image: lakehouse/spark:4.1.4",
        'ok_or_exists "role" "$(api POST /principal-roles {"name":"pipeline_role"})"',
        'echo "pipeline credentials: set"',
    ],
)
def test_guard_ignores_names_that_are_not_settings(line):
    assert not is_hard_coded(line)


def test_no_hard_coded_endpoints_or_catalog_name_outside_the_settings():
    """Executive requirement: endpoints and the catalog name come from variables (only settings.toml has them)."""
    offenders = []
    for base in ("deploy", "scripts"):
        for f in (ROOT / base).rglob("*"):
            skip = f.suffix in {".md", ".pyc"} or "__pycache__" in f.parts or f == ROOT / "deploy" / "settings.toml"
            if f.is_file() and not skip:
                for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                    if is_hard_coded(line):
                        offenders.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not offenders, offenders


def test_a_wrong_declaration_is_a_usage_error_and_writes_no_env(tmp_path, capsys, monkeypatch):
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "settings.toml").write_text("")
    (tmp_path / "deploy" / "secrets.toml").write_text('[secrets]\nA = { kind = "nope", about = "x" }\n')
    monkeypatch.setattr(gen_env, "ROOT", tmp_path)
    env = tmp_path / ".env"
    assert gen_env.main(["--env", str(env)]) == 2
    assert not env.exists() and "secrets.toml" in capsys.readouterr().err


def test_an_env_that_cannot_be_decoded_is_a_usage_error_and_stays(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_bytes(b"\xff\xfe")
    assert gen_env.main(["--env", str(env)]) == 2
    assert env.read_bytes() == b"\xff\xfe" and "cannot update" in capsys.readouterr().err
