"""Dashboards as code and the pipeline exporter (issue #182, ADR-0007 s6). No Docker needed."""

import json
import re
from pathlib import Path

import pytest
import trino
import yaml
from prometheus_client import CollectorRegistry, generate_latest

from orchestration import exporter

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "deploy" / "config"
ASSETS = CONFIG_DIR / "superset" / "assets"
GRAFANA = CONFIG_DIR / "grafana"
CUBES = {
    c["name"]: {x["name"] for key in ("dimensions", "measures") for x in c.get(key, [])}
    for f in (ROOT / "semantic" / "model" / "cubes").glob("*.yml")
    for c in yaml.safe_load(f.read_text())["cubes"]
}


def load(folder: str) -> list[dict]:
    return [yaml.safe_load(p.read_text()) for p in sorted((ASSETS / folder).rglob("*.yaml"))]


def test_superset_assets_refer_to_each_other_and_to_the_cube_models():
    databases = {d["database_name"]: d for d in load("databases")}
    assert sorted(databases) == ["cube_sql", "trino_audit"]
    database = databases["cube_sql"]
    assert database["database_name"] == "cube_sql" and database["impersonate_user"] is True
    assert "XXXXXXXXXX@cube:${CPORT_CUBE_SQL}/" in database["sqlalchemy_uri"]  # no password in the repo
    datasets = {d["uuid"]: d for d in load("datasets")}
    for d in [d for d in datasets.values() if d["database_uuid"] != databases["trino_audit"]["uuid"]]:
        assert d["database_uuid"] == database["uuid"]
        assert d["table_name"] in CUBES  # cubes carry the gold table names, which gives OpenMetadata the lineage
        for metric in d["metrics"]:
            member = re.fullmatch(r"MEASURE\((\w+)\)", metric["expression"]).group(1)
            assert member in CUBES[d["table_name"]], f"{d['table_name']}.{member}"
    charts = {c["uuid"]: c for c in load("charts")}
    for c in [c for c in charts.values() if c["params"].get("query_mode") != "raw"]:
        metrics = {m["metric_name"] for m in datasets[c["dataset_uuid"]]["metrics"]}
        used = c["params"].get("metrics", []) + ([c["params"]["metric"]] if c["params"].get("metric") else [])
        assert used and set(used) <= metrics, c["slice_name"]
    boards = load("dashboards")
    assert sorted(b["slug"] for b in boards) == ["audit", "funnel", "sales"]
    nodes = [n for b in boards for n in b["position"].values() if isinstance(n, dict)]
    placed = [n["meta"]["uuid"] for n in nodes if n.get("type") == "CHART"]
    assert sorted(placed) == sorted(charts)


def render(*sources) -> str:
    registry = CollectorRegistry()
    registry.register(exporter.Collector(list(sources)))
    return generate_latest(registry).decode()


def render_samples(samples: list) -> str:
    source = exporter.Source("test", lambda: samples, 60)
    source.refresh()
    return render(source)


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
    text = render_samples(exporter.run_samples(runs) + exporter.check_samples(nodes))
    assert 'lakehouse_dagster_last_run_timestamp_seconds{dagster_job="daily_batch"} 300.0\n' in text
    assert 'lakehouse_dagster_last_run_success{dagster_job="daily_batch"} 0.0\n' in text
    assert 'lakehouse_dagster_last_run_duration_seconds{dagster_job="daily_batch"} 30.0\n' in text
    assert 'lakehouse_dagster_runs{dagster_job="daily_batch",status="SUCCESS"} 1.0\n' in text
    assert 'lakehouse_dagster_asset_check_failed{asset="gold/t",check="not_null",severity="WARN"} 1.0\n' in text
    assert "never_ran" not in text
    assert not re.search(r"[{,]job=", text)  # `job` is Prometheus' own label and would be renamed


def test_exporter_reads_all_tables_with_one_statement():
    sql = exporter.table_stats_sql([("gold", "a"), ("silver", 'b"c')])
    assert sql.count(" UNION ALL ") == 1 and '"silver"."b""c$files"' in sql and '"gold"."a$snapshots"' in sql
    text = render_samples(exporter.table_samples([["gold", "a", 2, 123.5, 3, 4096], ["gold", "empty", 0, None, 0, 0]]))
    assert 'lakehouse_iceberg_data_files{schema="gold",table="a"} 3.0\n' in text
    assert 'lakehouse_table_last_commit_timestamp_seconds{schema="gold",table="a"} 123.5\n' in text
    assert 'last_commit_timestamp_seconds{schema="gold",table="empty"}' not in text


def test_exporter_lists_every_table_of_the_lakehouse():
    """svc-exporter cannot list tables, so a new model or bronze table must be added to `exporter.TABLES`."""
    transform = ROOT / "transform"
    sources = yaml.safe_load((transform / "models" / "sources.yml").read_text())["sources"]
    snapshots = yaml.safe_load((transform / "snapshots" / "dim_customer.yml").read_text())["snapshots"]
    built = {
        "bronze": {t["name"] for s in sources for t in s["tables"]},
        "silver": {p.stem for p in (transform / "models" / "silver").glob("*.sql")},
        "gold": {p.stem for p in (transform / "models" / "gold").glob("*.sql")} | {s["name"] for s in snapshots},
    }
    assert {schema: set(names) for schema, names in exporter.TABLES.items()} == built


def test_exporter_skips_tables_that_do_not_exist_yet():
    class Cursor:
        statements: list = []

        def execute(self, sql):
            self.statements.append(sql)
            if '"new$snapshots"' in sql:
                message = """line 1:22: Table 'lakehouse.gold."new$snapshots"' does not exist"""
                raise trino.exceptions.TrinoUserError({"message": message})

        def fetchall(self):
            return [["gold", "a", 1, 5.0, 1, 10]]

    samples = exporter.read_tables(Cursor(), [("gold", "a"), ("gold", "new")])
    assert len(samples) == 4 and len(Cursor.statements) == 2 and "new" not in Cursor.statements[-1]


def test_exporter_keeps_the_other_sources_when_one_fails():
    def broken():
        raise OSError("not running")

    good = exporter.Source("dagster", lambda: [exporter.sample("lakehouse_iceberg_snapshots", 1, table="t")], 60)
    bad = exporter.Source("trino", broken, 300)
    for source in (good, bad):
        source.refresh()
    text = render(good, bad)
    assert 'lakehouse_exporter_up{source="dagster"} 1.0\n' in text
    assert 'lakehouse_exporter_up{source="trino"} 0.0\n' in text
    assert 'lakehouse_iceberg_snapshots{table="t"} 1.0\n' in text


def dashboards() -> dict[str, dict]:
    return {p.stem: json.loads(p.read_text()) for p in (GRAFANA / "dashboards").glob("*.json")}


def test_dashboards_query_only_metrics_the_exporter_and_the_trino_job_provide():
    exprs = [t["expr"] for b in dashboards().values() for p in b["panels"] for t in p["targets"]]
    assert {m for e in exprs for m in re.findall(r"lakehouse_\w+", e)} <= set(exporter.HELP)
    fragment = yaml.safe_load((CONFIG_DIR / "prometheus" / "trino.yml.tmpl").read_text().replace("${", "{"))
    keep = re.compile(fragment[0]["metric_relabel_configs"][0]["regex"])
    used = {m for e in exprs for m in re.findall(r"trino_\w+", e)}
    assert used and all(keep.fullmatch(m) for m in used), used


@pytest.mark.parametrize("token", ["", "proxy-password"])
def test_exporter_sends_the_login_proxy_token(monkeypatch, token):
    sent = []

    def post_json(url, body, headers):
        sent.append(headers.get("Dagster-Cloud-Api-Token"))
        return {"data": {"runsOrError": {"__typename": "Runs", "results": []}, "assetNodes": []}}

    monkeypatch.setattr(exporter, "post_json", post_json)
    exporter.collect_dagster({"DAGSTER_URL": "http://dagster-webserver:3000", "DAGSTER_PROXY_PASSWORD": token})
    assert sent == [token or None] * 2
