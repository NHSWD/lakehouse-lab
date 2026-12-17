"""Dashboards as code and the pipeline exporter (issue #182, ADR-0007 s6). No Docker needed."""

import importlib.util
import json
import re
import threading
import tomllib
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import yaml

from orchestration import exporter

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "compose"
SERVICES = yaml.safe_load((COMPOSE_DIR / "docker-compose.yml").read_text())["services"]
ASSETS = COMPOSE_DIR / "superset" / "assets"
GRAFANA = COMPOSE_DIR / "grafana"
CUBES = {
    c["name"]: {x["name"] for key in ("dimensions", "measures") for x in c.get(key, [])}
    for f in (ROOT / "semantic" / "model" / "cubes").glob("*.yml")
    for c in yaml.safe_load(f.read_text())["cubes"]
}


def load(folder: str) -> list[dict]:
    return [yaml.safe_load(p.read_text()) for p in sorted((ASSETS / folder).rglob("*.yaml"))]


def test_superset_assets_refer_to_each_other_and_to_the_cube_models():
    (database,) = load("databases")
    assert database["database_name"] == "cube_sql" and database["impersonate_user"] is True
    assert "XXXXXXXXXX@cube:${CPORT_CUBE_SQL}/" in database["sqlalchemy_uri"]  # no password in the repo
    datasets = {d["uuid"]: d for d in load("datasets")}
    for d in datasets.values():
        assert d["database_uuid"] == database["uuid"]
        assert d["table_name"] in CUBES  # cubes carry the gold table names, which gives OpenMetadata the lineage
        for metric in d["metrics"]:
            member = re.fullmatch(r"MEASURE\((\w+)\)", metric["expression"]).group(1)
            assert member in CUBES[d["table_name"]], f"{d['table_name']}.{member}"
    charts = {c["uuid"]: c for c in load("charts")}
    for c in charts.values():
        metrics = {m["metric_name"] for m in datasets[c["dataset_uuid"]]["metrics"]}
        used = c["params"].get("metrics", []) + ([c["params"]["metric"]] if c["params"].get("metric") else [])
        assert used and set(used) <= metrics, c["slice_name"]
    boards = load("dashboards")
    assert sorted(b["slug"] for b in boards) == ["funnel", "sales"]
    nodes = [n for b in boards for n in b["position"].values() if isinstance(n, dict)]
    placed = [n["meta"]["uuid"] for n in nodes if n.get("type") == "CHART"]
    assert sorted(placed) == sorted(charts)


def test_superset_import_fills_the_port_and_superset_init_runs_it():
    spec = importlib.util.spec_from_file_location("import_assets", COMPOSE_DIR / "superset" / "import_assets.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    files = module.contents(ASSETS, {"CPORT_CUBE_SQL": "1234"})
    assert "@cube:1234/cube" in files[module.DATABASE_FILE] and "metadata.yaml" in files
    assert not any("${" in text for text in files.values())
    init = SERVICES["superset-init"]
    assert "python /app/import_assets.py" in str(init["command"])
    assert "./superset/assets:/app/assets:ro" in init["volumes"]


def test_exporter_turns_dagster_replies_into_samples():
    runs = [  # newest first
        {"jobName": "daily_batch", "status": "STARTED", "startTime": 300.0, "endTime": None},
        {"jobName": "daily_batch", "status": "FAILURE", "startTime": 200.0, "endTime": 230.0},
        {"jobName": "daily_batch", "status": "SUCCESS", "startTime": 100.0, "endTime": 110.0},
    ]
    checks = [
        {
            "name": "not_null",
            "executionForLatestMaterialization": {"status": "FAILED", "evaluation": {"severity": "WARN"}},
        },
        {"name": "never_ran", "executionForLatestMaterialization": None},
    ]
    nodes = [
        {"assetKey": {"path": ["gold", "t"]}, "assetChecksOrError": {"checks": checks}},
        {"assetKey": {"path": ["x"]}, "assetChecksOrError": {"__typename": "AssetCheckNeedsMigrationError"}},
    ]
    text = exporter.render(exporter.run_samples(runs) + exporter.check_samples(nodes))
    assert 'lakehouse_dagster_last_run_timestamp_seconds{dagster_job="daily_batch"} 300\n' in text
    assert 'lakehouse_dagster_last_run_success{dagster_job="daily_batch"} 0\n' in text
    assert 'lakehouse_dagster_last_run_duration_seconds{dagster_job="daily_batch"} 30\n' in text
    assert 'lakehouse_dagster_runs{dagster_job="daily_batch",status="SUCCESS"} 1\n' in text
    assert 'lakehouse_dagster_asset_check_failed{asset="gold/t",check="not_null",severity="WARN"} 1\n' in text
    assert "never_ran" not in text
    assert not re.search(r"[{,]job=", text)  # `job` is Prometheus' own label and would be renamed


def test_exporter_reads_all_tables_with_one_statement():
    sql = exporter.table_stats_sql([("gold", "a"), ("silver", 'b"c')])
    assert sql.count(" UNION ALL ") == 1 and '"silver"."b""c$files"' in sql and '"gold"."a$snapshots"' in sql
    text = exporter.render(exporter.table_samples([["gold", "a", 2, 123.5, 3, 4096], ["gold", "empty", 0, None, 0, 0]]))
    assert 'lakehouse_iceberg_data_files{schema="gold",table="a"} 3\n' in text
    assert 'lakehouse_table_last_commit_timestamp_seconds{schema="gold",table="a"} 123.5\n' in text
    assert 'last_commit_timestamp_seconds{schema="gold",table="empty"}' not in text


def test_exporter_serves_the_other_sources_when_one_fails():
    def broken():
        raise OSError("not running")

    good = exporter.Source("dagster", lambda: [exporter.sample("lakehouse_iceberg_snapshots", 1, table="t")], 60)
    bad = exporter.Source("trino", broken, 300)
    for source in (good, bad):
        source.refresh()
    server = ThreadingHTTPServer(("127.0.0.1", 0), exporter.handler([good, bad]))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        text = urllib.request.urlopen(f"{url}/metrics", timeout=5).read().decode()
        assert urllib.request.urlopen(f"{url}/health", timeout=5).status == 200
    finally:
        server.shutdown()
        server.server_close()
    assert 'lakehouse_exporter_up{source="dagster"} 1\n' in text and 'lakehouse_exporter_up{source="trino"} 0\n' in text
    assert 'lakehouse_iceberg_snapshots{table="t"} 1\n' in text


def dashboards() -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text()) for p in (GRAFANA / "dashboards").glob("*.json")}


def test_four_grafana_dashboards_are_provisioned_and_use_the_datasource():
    boards = dashboards()
    assert sorted(boards) == ["containers", "dagster-health", "query-engines", "storage-catalog"]
    for uid, board in boards.items():
        assert board["uid"] == uid and board["panels"]
        for p in board["panels"]:
            assert {p["datasource"]["uid"], *(t["datasource"]["uid"] for t in p["targets"])} == {"prometheus"}
    provider = yaml.safe_load((GRAFANA / "provisioning" / "dashboards" / "repository.yml").read_text())["providers"][0]
    assert f"./grafana/dashboards:{provider['options']['path']}:ro" in SERVICES["grafana"]["volumes"]


def test_dashboards_query_only_metrics_the_exporter_and_the_trino_job_provide():
    exprs = [t["expr"] for b in dashboards().values() for p in b["panels"] for t in p["targets"]]
    assert {m for e in exprs for m in re.findall(r"lakehouse_\w+", e)} <= set(exporter.HELP)
    fragment = yaml.safe_load((COMPOSE_DIR / "prometheus" / "trino.yml.tmpl").read_text().replace("${", "{"))
    keep = re.compile(fragment[0]["metric_relabel_configs"][0]["regex"])
    used = {m for e in exprs for m in re.findall(r"trino_\w+", e)}
    assert used and all(keep.fullmatch(m) for m in used), used


def test_container_dashboard_matches_the_budgets_and_the_profiles():
    budgets = tomllib.loads((ROOT / "deploy" / "budgets.toml").read_text())["profiles"]
    panel = next(p for p in dashboards()["containers"]["panels"] if "profile budget" in p["title"])
    assert {t["legendFormat"] for t in panel["targets"]} <= set(budgets)
    for t in panel["targets"]:
        profile = t["legendFormat"]
        members = {n for n, s in SERVICES.items() if s["profiles"] == [profile] and s.get("restart") != "no"}
        assert set(re.search(r'compose_service=~"([^"]+)"', t["expr"]).group(1).split("|")) == members, profile
        assert f"({budgets[profile]} * 1073741824)" in t["expr"]
    with_services = {s["profiles"][0] for s in SERVICES.values() if s.get("restart") != "no"}
    assert {t["legendFormat"] for t in panel["targets"]} == with_services


def test_trino_scrape_job_logs_in_as_svc_prom_over_https():
    prom = SERVICES["prometheus"]
    assert "./prometheus/trino.yml.tmpl" in str(prom["volumes"]) and "BI_SSO" in prom["environment"]
    fragment = (COMPOSE_DIR / "prometheus" / "trino.yml.tmpl").read_text()
    assert "scheme: https" in fragment and "client_id: svc-prom" in fragment and "insecure_skip_verify" not in fragment
    assert "client_secret:" not in fragment  # the secret comes from a file written at start
