import base64
import re
import stat
from pathlib import Path

import pytest

from scripts import gen_env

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


NON_SECRET = {
    "S3_ENDPOINT": "http://seaweedfs-s3:8333",
    "S3_REGION": "us-east-1",
    "POLARIS_URL": "http://polaris:8181",
    "POLARIS_CATALOG": "lakehouse",
    "S3_BUCKET_LANDING": "landing",
    "S3_BUCKET_WAREHOUSE": "warehouse",
    "S3_BUCKET_CHECKPOINTS": "checkpoints",
    "POLARIS_PIPELINE_PRINCIPAL": "pipeline",
    "POLARIS_REALM": "POLARIS",
    "POLARIS_DB_URL": "jdbc:postgresql://postgres:5432/polaris?currentSchema=polaris_schema",
    "SPARK_REMOTE": "sc://spark:15002",
    "TRINO_HOST": "trino",
    "TRINO_PORT": "8080",
    "SHOP_API_URL": "http://shop-api:8000",
    "KAFKA_BROKERS": "redpanda:9092",
    "RUNTIME__DLTHUB_TELEMETRY": "false",
    "KEYCLOAK_REALM": "lakehouse",
    "KEYCLOAK_ADMIN_USER": "admin",
    "CUBE_SQL_PERSONAS": "data_engineer,analyst,regional_analyst,business_user,data_scientist",
    "OLLAMA_URL": "http://host.docker.internal:11434",
    "OLLAMA_CHAT_MODEL": "qwen2.5:7b",
    "OLLAMA_EMBED_MODEL": "nomic-embed-text",
    "ANTHROPIC_MODEL": "claude-sonnet-5-5",  # provider off by default, no key
    "LANGSMITH_TRACING": "false",  # ADR-0009 s4: opt-in, off and keyless by default
    "LANGSMITH_API_KEY": "",
}


@pytest.fixture(autouse=True)
def _no_repo_tls(tmp_path, monkeypatch):
    monkeypatch.setattr(gen_env, "TLS_DIR", tmp_path / "tls")


def test_example_names_are_the_adr_contract():
    names = re.findall(r"^([A-Z][A-Z0-9_]*)=", (ROOT / ".env.example").read_text(), re.M)
    assert names == NAMES + list(NON_SECRET)  # the ADR secrets (0003 s4, 0005 s7), then the non-secret settings


def test_creates_0600_with_values_and_never_overwrites(tmp_path, capsys):
    env = tmp_path / ".env"
    assert gen_env.main(["--example", str(ROOT / ".env.example"), "--env", str(env)]) == 0
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    values = dict(line.split("=", 1) for line in env.read_text().splitlines() if "=" in line and line[0] != "#")
    assert list(values) == NAMES + list(NON_SECRET) + list(gen_env.load_ports(ROOT / "deploy" / "ports.toml"))
    assert {k: values[k] for k in NON_SECRET} == NON_SECRET
    secrets_ = [values[n] for n in NAMES]
    assert all(len(v) >= 20 for v in secrets_) and len(set(secrets_)) == len(NAMES)
    before = env.read_text()
    assert gen_env.main(["--example", str(ROOT / ".env.example"), "--env", str(env)]) == 0
    assert env.read_text() == before
    assert "left untouched" in capsys.readouterr().out


@pytest.mark.parametrize("old", ["POSTGRES_PASSWORD=keep\n", "POSTGRES_PASSWORD=keep\nJUPYTER_TOKEN=\n"])
def test_existing_env_gets_a_jupyter_token_once_and_no_other_secret(tmp_path, capsys, old):
    env = tmp_path / ".env"
    env.write_text(old)
    assert gen_env.main(["--env", str(env)]) == 0
    values = gen_env.read_values(env.read_text())
    assert re.fullmatch(r"[0-9a-f]{48}", values["JUPYTER_TOKEN"])
    assert values["POSTGRES_PASSWORD"] == "keep" and "S3_SECRET_KEY" not in values
    for name in gen_env.LATE_SECRETS[1:]:  # governance secrets (ADR-0006) are added too
        assert values[name]
    assert len(values["OAUTH2_PROXY_DAGSTER_COOKIE_SECRET"]) == 32  # oauth2-proxy: 16, 24 or 32 bytes
    assert values["JUPYTER_TOKEN"] not in capsys.readouterr().out
    before = env.read_text()
    assert gen_env.main(["--env", str(env)]) == 0
    assert env.read_text() == before


def test_the_openmetadata_fernet_key_is_32_random_bytes_in_base64url():
    """#325: not the chart's public default. OpenMetadata builds a Fernet key from it, which takes exactly 32 bytes."""
    a, b = (gen_env.random_value("OPENMETADATA_FERNET_KEY") for _ in range(2))
    assert a != b and re.fullmatch(r"[A-Za-z0-9_-]{43}=", a)
    assert len(base64.urlsafe_b64decode(a)) == 32


def test_tls_pem_is_created_once_with_the_sans(tmp_path):
    openssl = pytest.importorskip("shutil").which("openssl")
    if not openssl:
        pytest.skip("needs openssl")
    tls = tmp_path / "tls"
    assert gen_env.main(["--env", str(tmp_path / ".env"), "--tls-dir", str(tls)]) == 0
    pem = tls / "trino.pem"
    text = pem.read_text()
    assert "BEGIN CERTIFICATE" in text and "PRIVATE KEY" in text
    ca = (tls / "ca.pem").read_text()
    assert "PRIVATE KEY" not in ca and text.startswith(ca)  # the same certificate, without the key
    assert sorted(p.name for p in tls.iterdir()) == ["ca.pem", "trino.pem"]  # temp files removed
    assert gen_env.main(["--env", str(tmp_path / ".env"), "--tls-dir", str(tls)]) == 0
    assert pem.read_text() == text  # never replaced
    (tls / "ca.pem").unlink()  # a setup from before the split gave the key to clients: a new pair
    assert gen_env.main(["--env", str(tmp_path / ".env"), "--tls-dir", str(tls)]) == 0
    assert pem.read_text() != text and pem.read_text().startswith((tls / "ca.pem").read_text())


def test_gitignore_covers_env():
    assert re.search(r"^\.env$", (ROOT / ".gitignore").read_text(), re.M)
    assert re.search(r"^deploy/config/trino/tls/$", (ROOT / ".gitignore").read_text(), re.M)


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


def test_no_hard_coded_endpoints_or_catalog_name_outside_env_example():
    """Executive requirement: endpoints and the catalog name come from variables (.env.example is the only source)."""
    offenders = []
    for base in ("deploy", "scripts"):
        for f in (ROOT / base).rglob("*"):
            if f.is_file() and f.suffix not in {".md", ".pyc"} and "__pycache__" not in f.parts:
                for n, line in enumerate(f.read_text(errors="ignore").splitlines(), 1):
                    if is_hard_coded(line):
                        offenders.append(f"{f.relative_to(ROOT)}:{n}: {line.strip()}")
    assert not offenders, offenders


def test_an_unreadable_template_is_a_usage_error_and_writes_no_env(tmp_path, capsys):
    env = tmp_path / ".env"
    assert gen_env.main(["--example", str(tmp_path / "missing"), "--env", str(env)]) == 2
    assert not env.exists() and "cannot use" in capsys.readouterr().err


def test_an_env_that_cannot_be_decoded_is_a_usage_error_and_stays(tmp_path, capsys):
    env = tmp_path / ".env"
    env.write_bytes(b"\xff\xfe")
    assert gen_env.main(["--env", str(env), "--tls-dir", str(tmp_path / "tls")]) == 2
    assert env.read_bytes() == b"\xff\xfe" and "cannot update" in capsys.readouterr().err


def test_without_openssl_no_certificate_is_written(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(gen_env.shutil, "which", lambda name: None)
    gen_env.ensure_tls(tmp_path / "tls")
    assert not (tmp_path / "tls").exists() and "openssl not found" in capsys.readouterr().err


def test_a_failing_openssl_leaves_no_key_behind(tmp_path, monkeypatch, capsys):
    def fail(args, **_):
        Path(args[args.index("-keyout") + 1]).write_text("partial key")
        raise gen_env.subprocess.CalledProcessError(1, args)

    monkeypatch.setattr(gen_env.shutil, "which", lambda name: "/usr/bin/openssl")
    monkeypatch.setattr(gen_env.subprocess, "run", fail)
    gen_env.ensure_tls(tmp_path)
    assert not list(tmp_path.iterdir()) and "cannot create" in capsys.readouterr().err
