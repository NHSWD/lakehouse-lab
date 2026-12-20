"""Static checks of the `bi` and `obs` profiles (issue #179, ADR-0007). No Docker needed."""

import re
import tomllib
from pathlib import Path

from scripts import budget, gen_env

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "compose"
CONFIG_DIR = ROOT / "deploy" / "config"
IMAGES_DIR = ROOT / "deploy" / "images"
COMPOSE = (COMPOSE_DIR / "docker-compose.yml").read_text()
_text = COMPOSE.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
_parts = re.split(r"^  ([a-z][a-z0-9-]*):\n", _text, flags=re.M)
SERVICES = dict(zip(_parts[1::2], _parts[2::2], strict=True))
BI = {n: b for n, b in SERVICES.items() if "profiles: [bi]" in b}
OBS = {n: b for n, b in SERVICES.items() if "profiles: [obs]" in b}
PORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())


def mem(body: str) -> int:
    return budget.parse_mem(re.search(r"mem_limit: (\S+)", body).group(1))


def test_profile_members_and_limits_follow_the_adr_table():
    assert {n: mem(b) // 2**20 for n, b in BI.items()} == {"cube": 768, "superset-init": 768, "superset": 1024}
    assert {n: mem(b) // 2**20 for n, b in OBS.items()} == {
        "prometheus": 512,
        "grafana": 768,
        "cadvisor": 128,
        "postgres-exporter": 64,
        "dagster-exporter": 128,
    }


def test_profiles_fit_their_budgets():
    table = budget.load_table()
    assert sum(map(mem, BI.values())) / budget.GIB <= table.profiles["bi"]
    assert sum(map(mem, OBS.values())) / budget.GIB <= table.profiles["obs"]


def test_long_running_services_have_health_checks_and_images_are_pinned():
    for name, body in {**BI, **OBS}.items():
        image = re.search(r"^    image: (\S+)", body, re.M).group(1)
        assert image.startswith("lakehouse/") or re.search(r":[^@]+@sha256:[0-9a-f]{64}$", image), name
        assert "healthcheck:" in body or name == "superset-init", name


def test_only_the_adr_ports_are_published():
    published = {n for n, b in {**BI, **OBS}.items() if "ports:" in b}
    assert published == {"cube", "superset", "prometheus", "grafana"}
    assert "expose" in SERVICES["cube"] and "15432" not in SERVICES["cube"]  # the SQL port comes from CPORT_CUBE_SQL


def test_prometheus_targets_use_container_port_variables():
    text = (CONFIG_DIR / "prometheus" / "prometheus.yml.tmpl").read_text()
    names = ("prometheus", "cadvisor", "postgres-exporter", "polaris-mgmt", "seaweedfs-metrics", "dagster-exporter")
    used = set(re.findall(r"\$\{(CPORT_[A-Z_]+)\}", text))
    assert used == {gen_env.port_var(n, "CPORT_") for n in names}
    assert all(n in PORTS["container"] for n in names)
    assert not re.search(r":\d{4}\b", text)
    for var in used:  # passed to the container and substituted by the entrypoint
        assert f"{var}: ${{{var}:?" in SERVICES["prometheus"]
        assert f"[$$]{{{var}}}" in SERVICES["prometheus"]
    assert "CPORT_PROMETHEUS" in SERVICES["grafana"]


def test_exited_containers_leave_the_ram_panels():
    text = (CONFIG_DIR / "prometheus" / "prometheus.yml.tmpl").read_text()
    job = text.split("- job_name: cadvisor")[1].split("- job_name:")[0]
    assert "track_timestamps_staleness: true" in job


def test_superset_image_pins_base_and_extras():
    text = (IMAGES_DIR / "superset" / "Dockerfile").read_text()
    assert re.search(r"^FROM apache/superset:6\.1\.0@sha256:[0-9a-f]{64}$", text, re.M)
    for pkg in ("psycopg2-binary", "trino", "authlib"):
        assert re.search(rf"\b{pkg}==\d", text), pkg


def test_cube_runs_without_cube_store_and_on_the_https_listener():
    body = SERVICES["cube"]
    assert "CUBEJS_CACHE_AND_QUEUE_DRIVER: memory" in body and 'CUBEJS_DEV_MODE: "false"' in body
    assert "CUBEJS_DB_PORT: ${CPORT_TRINO_HTTPS:" in body


def test_seaweedfs_serves_metrics():
    assert "-metricsPort" in (CONFIG_DIR / "seaweedfs" / "entrypoint.sh").read_text()
    assert "SEAWEEDFS_METRICS_PORT: ${CPORT_SEAWEEDFS_METRICS:" in SERVICES["seaweedfs"]
