"""Static checks of the `etl` profile (issue #35, ADR-0002, ADR-0003). No Docker needed."""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import budget

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "compose"
CONFIG_DIR = ROOT / "deploy" / "config"
IMAGES_DIR = ROOT / "deploy" / "images"
COMPOSE = (COMPOSE_DIR / "docker-compose.yml").read_text()
SERVICES_TEXT = COMPOSE.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
_parts = re.split(r"^  ([a-z][a-z0-9-]*):\n", SERVICES_TEXT, flags=re.M)
SERVICES = dict(zip(_parts[1::2], _parts[2::2], strict=True))
ETL = {name: body for name, body in SERVICES.items() if "profiles: [etl]" in body}


def mem(body: str) -> int:
    return budget.parse_mem(re.search(r"mem_limit: (\S+)", body).group(1))


def test_etl_services_have_limits_and_health_checks():
    assert set(ETL) == {
        "spark",
        "dagster-daemon",
        "dagster-webserver",
        "shop-api",
        "redpanda",
        "jupyterlab",
        "clickstream-producer",
    }
    for name, body in ETL.items():
        assert "healthcheck:" in body, name
        assert mem(body) > 0


def test_budgets_hold():
    table = budget.load_table()
    etl = sum(mem(b) for b in ETL.values()) / budget.GIB
    core = sum(mem(b) for n, b in SERVICES.items() if "profiles: [core]" in b) / budget.GIB
    assert etl <= table.profiles["etl"]
    assert core + etl <= 14  # ADR-0002 s2


def test_spark_driver_heap_is_at_most_70_percent_of_mem_limit():
    heap = re.search(r"--driver-memory (\S+)", (CONFIG_DIR / "spark" / "entrypoint.sh").read_text()).group(1)
    assert budget.parse_mem(heap) <= 0.7 * mem(ETL["spark"])


def test_images_are_built_here_or_pinned_by_digest():
    for name, body in ETL.items():
        image = re.search(r"^    image: (\S+)", body, re.M).group(1)
        assert image.startswith("lakehouse/") or re.search(r":[^@]+@sha256:[0-9a-f]{64}$", image), name


@pytest.mark.parametrize("name", ["shop-api", "redpanda"])
def test_internal_services_publish_no_host_port(name):
    assert "ports:" not in ETL[name]


def test_jupyterlab_cannot_start_without_a_token():
    assert "JUPYTER_TOKEN: ${JUPYTER_TOKEN:?" in ETL["jupyterlab"]
    dockerfile = (IMAGES_DIR / "jupyter" / "Dockerfile").read_text()
    assert not re.search(r"(token|password)=", ETL["jupyterlab"] + dockerfile, re.I)


def test_only_cadvisor_mounts_the_docker_socket_read_only():
    """ADR-0007 s6: cAdvisor needs it for per-container series; nothing else may have it."""
    holders = {n for n, b in SERVICES.items() if "docker.sock" in b}
    assert holders == {"cadvisor"}
    assert "/var/run/docker.sock:/var/run/docker.sock:ro" in SERVICES["cadvisor"]
    assert "ports:" not in SERVICES["cadvisor"]


@pytest.mark.parametrize("image", ["spark", "dagster", "jupyter", "dagster-exporter"])
def test_images_and_downloads_are_pinned(image):
    text = (IMAGES_DIR / image / "Dockerfile").read_text()
    froms = re.findall(r"^FROM (\S+)", text, re.M)
    assert froms and all(re.search(r":[^@]+@sha256:[0-9a-f]{64}$", f) for f in froms)
    adds = re.findall(r"^ADD (.*)$", text, re.M)
    assert all(re.search(r"--checksum=sha256:[0-9a-f]{64}", a) for a in adds)


@pytest.mark.parametrize("image", ["dagster", "jupyter", "dagster-exporter"])
def test_python_requirements_are_hash_locked_and_match_the_direct_pins(image):
    lock = (IMAGES_DIR / image / "requirements.txt").read_text()
    locked = dict(re.findall(r"^([a-z0-9][a-z0-9._-]*)==([^\s;\\]+)", lock, re.M))
    direct = (IMAGES_DIR / image / "requirements.in").read_text()
    pins = re.findall(r"^([a-z0-9][a-z0-9-]*)==(\S+)", direct, re.M)
    assert pins and all(locked[name] == version for name, version in pins)
    blocks = re.split(r"^(?=[a-z0-9])", lock, flags=re.M)[1:]
    assert all("--hash=sha256:" in b for b in blocks)


def test_spark_redacts_every_secret_variable_name():
    text = (CONFIG_DIR / "spark" / "entrypoint.sh").read_text()
    regex = re.compile(re.search(r"^spark\.redaction\.regex (.+)$", text, re.M).group(1))
    for key in (
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
        "POLARIS_PIPELINE_CLIENT_SECRET",
        "spark.sql.catalog.c.credential",
        "spark.sql.catalog.c.s3.access-key-id",
        "spark.hadoop.fs.s3a.access.key",
    ):
        assert regex.search(key), key


@pytest.mark.parametrize(
    "script",
    [
        "scripts/smoke_etl.sh",
        "scripts/smoke_bi.sh",
        "scripts/smoke_obs.sh",
        "scripts/bi_obs_db.sh",
        "deploy/config/spark/entrypoint.sh",
        "deploy/config/seaweedfs/entrypoint.sh",
    ],
)
def test_shell_scripts_parse(script):
    assert subprocess.run(["sh", "-n", str(ROOT / script)], capture_output=True).returncode == 0


@pytest.mark.skipif(not shutil.which("make"), reason="needs make")
def test_smoke_etl_target_passes_the_env_file():
    r = subprocess.run(["make", "-n", "smoke-etl"], cwd=ROOT, capture_output=True, text=True, check=True)
    assert 'COMPOSE_ENV_FILES="$LAKEHOUSE_ENV_FILE" sh' in r.stdout
    assert "scripts/smoke_etl.sh" in r.stdout


def test_the_producer_is_never_started_by_make_up_and_stays_in_the_budget():
    body = ETL["clickstream-producer"]
    assert re.search(r"^    scale: 0$", body, re.M)  # scripts/budget.py counts it as 0; ADR-0005 s8 reserves it by hand
    assert mem(body) == 64 * 1024 * 1024
    assert "ports:" not in body
    etl = sum(mem(b) for b in ETL.values()) / budget.GIB
    assert etl <= budget.load_table().profiles["etl"]


def test_spark_gets_the_four_kafka_jars():
    text = (IMAGES_DIR / "spark" / "Dockerfile").read_text()
    jars = (
        "spark-sql-kafka-0-10_2.13-4.1.4",
        "spark-token-provider-kafka-0-10_2.13-4.1.4",
        "kafka-clients-3.9.1",
        "commons-pool2-2.12.1",
    )
    for jar in jars:
        assert f"{jar}.jar" in text, jar


def test_the_sink_pool_is_limited_to_one():
    text = (CONFIG_DIR / "dagster" / "dagster.yaml").read_text()
    assert re.search(r"^  pools:\n    default_limit: 1$", text, re.M)
