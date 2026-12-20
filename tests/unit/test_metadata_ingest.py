"""Static checks of the metadata ingestion (issue #147, ADR-0006 s4, s5). No Docker and no OpenMetadata needed."""

import json
import re
import shutil
from pathlib import Path

import pytest

from governance import ingest, rules
from scripts import k8s

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
ENV = {
    "TRINO_HOST": "trino",
    "TRINO_TLS_PORT": "8443",
    "POLARIS_CATALOG": "polaris",
    "TRINO_CA": "/etc/trino-tls/trino.pem",
    "DAGSTER_URL": "http://dagster-webserver:3000",
}


def tagged_columns(path: Path, model: str) -> list[str]:
    """Columns of `model` with `tags: [pii]` (the same indent-based reading as rules.pii_columns)."""
    cols: list[str] = []
    in_model, column = False, None
    for line in path.read_text().splitlines():
        if m := re.match(r"^  - name: (\S+)\s*$", line):
            in_model, column = m.group(1) == model, None
        elif m := re.match(r"^      - name: (\S+)\s*$", line):
            column = m.group(1)
        elif in_model and column and re.match(r"^        tags: \[pii\]\s*$", line):
            cols.append(column)
    return cols


def test_every_pii_meta_has_the_pii_tag():
    """ADR-0006 s3: OpenMetadata ignores `meta`, so the masks (meta) and the classification (tags) share one list."""
    for table, path in rules.PII_SOURCES.items():
        assert tagged_columns(path, table.split(".", 1)[1]) == rules.pii_columns(path, table.split(".", 1)[1]), table
    assert set(ingest.PII_COLUMNS) == {c for cols in rules.pii_tables().values() for c in cols}


def test_landing_covers_exactly_the_dbt_sources():
    sources = (ROOT / "transform" / "models" / "sources.yml").read_text()
    tables = set(re.findall(r"^      - name: (\w+)$", sources, re.M))
    assert set(ingest.LANDING) == tables
    containers = [c for c, _ in ingest.LANDING.values()]
    assert len(set(containers)) == len(containers)


def test_landing_edges_end_in_bronze_tables_of_the_trino_service():
    edges = ingest.landing_edges("polaris")
    assert all(dst.startswith("lakehouse-trino.polaris.bronze.") for _, dst in edges)
    assert all(src.startswith("landing.") for src, _ in edges)


def test_trino_workflow_logs_in_as_the_service_account_and_reads_only_the_star_schema():
    cfg = ingest.workflow(ingest.trino_source(ENV, "TOKEN"), "http://om/api", "OMJWT")
    conn = cfg["source"]["serviceConnection"]["config"]
    assert conn["authType"] == {"jwt": "TOKEN"}
    assert conn["username"] == "service-account-svc-e2e"
    assert conn["hostPort"] == "trino:8443"
    assert conn["verify"] == "/etc/trino-tls/trino.pem"  # verified, never disabled
    schemas = cfg["source"]["sourceConfig"]["config"]["schemaFilterPattern"]["includes"]
    assert schemas == ["^bronze$", "^silver$", "^gold$"]
    assert cfg["workflowConfig"]["openMetadataServerConfig"]["securityConfig"] == {"jwtToken": "OMJWT"}
    json.dumps(cfg)


def test_dbt_workflow_reads_a_file_named_manifest_json_and_ingests_tags_into_the_trino_service():
    src = ingest.dbt_source("/data/manifest.json")
    assert Path(src["sourceConfig"]["config"]["dbtConfigSource"]["dbtManifestFilePath"]).name == "manifest.json"
    assert src["serviceName"] == ingest.trino_source(ENV, "t")["serviceName"]  # tables and dbt meet in one service
    assert src["sourceConfig"]["config"]["includeTags"] is True


def test_dagster_workflow_targets_the_internal_webserver():
    assert ingest.dagster_source(ENV)["serviceConnection"]["config"]["host"] == "http://dagster-webserver:3000"


def test_verify_helpers():
    cols = [{"name": "email", "tags": [{"tagFQN": "dbtTags.pii"}]}, {"name": "customer_id", "tags": []}, {"name": "x"}]
    assert ingest.pii_tagged(cols) == {"email"}
    full = {"lakehouse-trino.polaris.silver.order_items", "lakehouse-trino.polaris.bronze.order_items"}
    full |= {"landing.order_items"}
    assert ingest.check_lineage(full, "polaris") == []
    assert ingest.check_lineage(full - {"landing.order_items"}, "polaris") == ["landing.order_items"]


def test_ingestion_service_is_a_governance_one_shot_that_make_up_never_starts():
    block = COMPOSE[COMPOSE.index("  openmetadata-ingestion:") :]
    block = block[: block.index("\nvolumes:")]
    assert "profiles: [governance]" in block
    assert re.search(r"^    scale: 0$", block, re.M)
    assert "mem_limit: 1g" in block
    assert "KEYCLOAK_SVC_E2E_SECRET" in block and "KEYCLOAK_SVC_DBT_SECRET" not in block
    assert ":ro" in block  # governance code, manifest and certificate are read-only mounts


def test_the_image_pins_the_server_version_with_hashes():
    base = ROOT / "deploy" / "images" / "openmetadata-ingestion"
    assert "openmetadata-ingestion[trino,dbt,dagster]==2.1.1.0" in (base / "requirements.in").read_text()
    assert "openmetadata/server:2.1.1@" in COMPOSE
    assert "--require-hashes" in (base / "Dockerfile").read_text()
    assert "--hash=sha256:" in (base / "requirements.txt").read_text()


def test_admin_password_is_generated_and_never_defaults():
    from scripts import gen_env  # noqa: PLC0415

    assert "OPENMETADATA_ADMIN_PASSWORD" in gen_env.LATE_SECRETS
    assert "OPENMETADATA_ADMIN_PASSWORD=\n" in (ROOT / ".env.example").read_text()
    assert "OPENMETADATA_ADMIN_PASSWORD:?" in COMPOSE
    assert not re.search(r"OPENMETADATA_ADMIN_[A-Z]+:-", COMPOSE)  # no fallback value in Compose
    src = (ROOT / "governance" / "ingest.py").read_text()
    assert src.count("INITIAL_ADMIN_PASSWORD") >= 3 and 'get("OPENMETADATA_ADMIN_PASSWORD"' not in src


def test_om_token_rotates_the_initial_password_once(monkeypatch):
    calls = []

    def fake(method, url, body=None, headers=None, timeout=60):
        calls.append((method, url.rsplit("/", 1)[1], body and body.get("password")))
        if url.endswith("/login") and body["password"] == ingest.b64("initial-not-it"):
            return {"accessToken": "T"}
        if url.endswith("/login") and body["password"] == ingest.b64(ingest.INITIAL_ADMIN_PASSWORD) and not rotated:
            return {"accessToken": "T0"}
        if url.endswith("/login") and rotated:
            return {"accessToken": "T1"}
        if url.endswith("changePassword"):
            rotated.append(1)
            assert body["newPassword"] == "gen" and body["username"] == "admin"
            return {}
        raise RuntimeError("POST x: HTTP 401")

    rotated: list[int] = []
    monkeypatch.setattr(ingest, "request", fake)
    env = {"OPENMETADATA_ADMIN_EMAIL": "admin@open-metadata.org", "OPENMETADATA_ADMIN_PASSWORD": "gen"}
    assert ingest.om_token("http://om/api", env) == "T1"
    assert ("PUT", "changePassword", None) in calls


def test_request_tolerates_empty_and_non_json_bodies(monkeypatch):
    class Resp:
        def __init__(self, raw):
            self.raw = raw

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return self.raw

    for raw, want in ((b"", {}), (b"Password updated", {}), (b'{"a": 1}', {"a": 1})):
        monkeypatch.setattr(ingest.urllib.request, "urlopen", lambda *a, _r=raw, **k: Resp(_r))
        assert ingest.request("PUT", "http://x/y", {"k": 1}) == want


def test_verify_asks_for_upstream_depth_3():
    assert "upstreamDepth=3" in Path(ingest.__file__).read_text()


def test_superset_source_reads_through_the_api_as_svc_om_and_links_to_trino():
    env = ENV | {"SUPERSET_URL": "http://superset:8088", "SUPERSET_OM_PASSWORD": "pw"}
    cfg = ingest.superset_source(env)
    conn = cfg["serviceConnection"]["config"]
    assert conn["type"] == "Superset" and conn["hostPort"] == "http://superset:8088"
    assert conn["connection"] == {"provider": "db", "username": "svc-om", "password": "pw"}
    assert cfg["sourceConfig"]["config"]["lineageInformation"] == {"dbServicePrefixes": [ingest.TRINO_SERVICE]}
    assert "SUPERSET_OM_PASSWORD" in COMPOSE.split("\n  openmetadata-ingestion:\n", 1)[1].split("\n  cube:", 1)[0]
    assert "svc-om" in COMPOSE and "SUPERSET_OM_PASSWORD" in COMPOSE.split("\n  superset-init:\n", 1)[1]


def test_superset_is_skipped_when_bi_is_not_running(monkeypatch):
    assert not ingest.superset_up({})
    monkeypatch.setattr(ingest, "request", lambda *a, **k: (_ for _ in ()).throw(OSError("down")))
    assert not ingest.superset_up({"SUPERSET_URL": "http://superset:8088", "SUPERSET_OM_PASSWORD": "pw"})


def cluster(tmp_path, status: str):
    """A Cluster whose runner plays kubectl and helm; returns it and the calls (argv, stdin)."""
    calls = []
    chart = tmp_path / "deploy" / "k8s" / "governance" / "charts"
    chart.mkdir(parents=True)
    (tmp_path / "governance").mkdir()
    (tmp_path / "governance" / "ingest.py").write_text("print()\n")
    shutil.copy(ROOT / "deploy" / "budgets.toml", tmp_path / "deploy")
    job = "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: openmetadata-ingestion\n"

    def fake(argv, stdin, timeout):
        calls.append((list(argv), stdin))
        if "template" in argv:
            return 0, f"---\nkind: Job\nmetadata:\n  name: governance-db\n---\n{job}", ""
        if "exec" in argv:
            return 0, "H4sIAAAA\n", ""
        if "get" in argv and "job" in argv:
            return 0, json.dumps({"status": {"conditions": [{"type": status, "status": "True"}]}}), ""
        return 0, "log line\n", ""

    c = k8s.Cluster(runner=fake, root=tmp_path)
    c.guard = lambda: None
    c.governance_installed = lambda: True
    return c, calls


def test_metadata_ingest_replaces_the_job_and_hands_it_the_code_and_manifest(tmp_path, capsys):
    c, calls = cluster(tmp_path, "Complete")
    c.metadata_ingest(pause=0)
    verbs = [next(v for v in ("template", "exec", "delete", "apply", "get", "logs") if v in a) for a, _ in calls]
    assert verbs == ["template", "exec", "apply", "delete", "apply", "get", "logs"]
    items = {o["metadata"]["name"]: o for o in json.loads(calls[2][1])["items"]}
    assert items["ingest-code"]["data"] == {"ingest.py": "print()\n"}
    assert items["dbt-manifest"]["binaryData"] == {"manifest.json.gz": "H4sIAAAA"}
    assert "name: openmetadata-ingestion" in calls[4][1] and "governance-db" not in calls[4][1]
    assert "log line" in capsys.readouterr().out


def test_metadata_ingest_fails_with_the_log_when_the_job_fails(tmp_path, capsys):
    c, _ = cluster(tmp_path, "Failed")
    with pytest.raises(k8s.Refused, match="failed"):
        c.metadata_ingest(pause=0)
    assert "log line" in capsys.readouterr().out


def test_metadata_ingest_needs_the_governance_release(tmp_path):
    c, calls = cluster(tmp_path, "Complete")
    c.governance_installed = lambda: False
    with pytest.raises(k8s.Refused, match="make up"):
        c.metadata_ingest()
    assert not calls
