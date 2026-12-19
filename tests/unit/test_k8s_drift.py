"""Drift test (ADR-0010 s10): images, memory limits and container ports of the Helm charts match docker-compose.yml and
deploy/ports.toml. Needs helm and the fetched chart archives (`make k8s-deps`); skipped without them, so a plain
`make check` stays offline. The CI chart job runs it after `make k8s-deps`."""

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "deploy" / "k8s"
COMPOSE = yaml.safe_load((ROOT / "deploy" / "compose" / "docker-compose.yml").read_text())["services"]
CPORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())["container"]
UNITS = {"m": 2**20, "g": 2**30}

# Compose service -> (chart, kind, rendered name, container name or None for the first, ports.toml [container] names)
MAP = {
    "postgres": ("core", "StatefulSet", "postgres", None, ["postgres"]),
    "polaris": ("core", "Deployment", "polaris", "polaris", ["polaris-api", "polaris-mgmt"]),
    "seaweedfs": (
        "core",
        "Deployment",
        "seaweedfs-all-in-one",
        "seaweedfs",
        ["seaweedfs-master", "seaweedfs-volume", "seaweedfs-filer", "seaweedfs-s3"],
    ),
    "trino": ("core", "Deployment", "trino-coordinator", "trino-coordinator", ["trino"]),
    "polaris-bootstrap": ("core", "Job", "polaris-bootstrap", None, []),
    "polaris-catalog-init": ("core", "Job", "polaris-catalog-init", None, []),
    "spark": ("etl", "Deployment", "spark", None, ["spark-ui", "spark-connect"]),
    "dagster-daemon": ("etl", "Deployment", "dagster-daemon", None, ["dagster-grpc"]),
    "dagster-webserver": ("etl", "Deployment", "dagster-webserver", None, ["dagster"]),
    "shop-api": ("etl", "Deployment", "shop-api", None, ["shop-api"]),
    "redpanda": ("etl", "StatefulSet", "redpanda", None, ["redpanda-kafka"]),
    "jupyterlab": ("etl", "Deployment", "jupyterlab", None, ["jupyterlab"]),
    "clickstream-producer": ("etl", "Job", "clickstream-producer", None, []),
    "keycloak": ("governance", "StatefulSet", "keycloak", "keycloak", ["keycloak"]),
    "oauth2-proxy-dagster": ("governance", "Deployment", "oauth2-proxy-dagster", None, ["oauth2-proxy"]),
    "oauth2-proxy-jupyter": ("governance", "Deployment", "oauth2-proxy-jupyter", None, ["oauth2-proxy"]),
    "audit-writer": ("governance", "Deployment", "audit-writer", None, ["audit-writer"]),
    "opensearch": ("governance", "StatefulSet", "opensearch", None, []),
    "openmetadata-server": (
        "governance",
        "Deployment",
        "openmetadata",
        "openmetadata",
        ["openmetadata", "openmetadata-admin"],
    ),
    "cube": ("bi", "Deployment", "cube", None, ["cube-api", "cube-sql"]),
    "superset": ("bi", "Deployment", "superset", None, ["superset"]),
    "superset-init": ("bi", "Job", "superset-init", None, []),
    "chat": ("ai", "Deployment", "chat", None, ["chat"]),
    "rag-index": ("ai", "Job", "rag-index", None, []),
    "prometheus": ("obs", "Deployment", "prometheus", "prometheus-server", ["prometheus"]),
    "grafana": ("obs", "Deployment", "grafana", "grafana", ["grafana"]),
    "postgres-exporter": ("obs", "Deployment", "postgres-exporter", None, ["postgres-exporter"]),
    "dagster-exporter": ("obs", "Deployment", "dagster-exporter", None, ["dagster-exporter"]),
}
CHARTS = ("core", "etl", "governance", "bi", "ai", "obs")

pytestmark = pytest.mark.skipif(
    not shutil.which("helm") or not all(list((K8S / c / "charts").glob("*.tgz")) for c in CHARTS),
    reason="needs helm and `make k8s-deps`",
)


def render(chart: str, *extra: str) -> list[dict]:
    args = ["helm", "template", f"lh-{chart}", str(K8S / chart), "-n", f"lakehouse-{chart}", "--skip-tests", *extra]
    if chart == "core":
        args += ["--set-file", f"trino.catalogs.lakehouse={ROOT}/deploy/compose/trino/catalog/catalog.properties.tmpl"]
    p = subprocess.run(args, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr[-800:]
    return [d for d in yaml.safe_load_all(p.stdout) if d]


@pytest.fixture(scope="module")
def rendered():
    return {
        "core": render("core"),
        "etl": render("etl", "--set", "workloads.clickstream-producer.enabled=true"),
        **{c: render(c) for c in CHARTS[2:]},
    }


def pod_container(docs, kind, name, container):
    (doc,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    cs = doc["spec"]["template"]["spec"]["containers"]
    return cs[0] if container is None else next(c for c in cs if c["name"] == container)


def mem_bytes(value: str) -> int:
    m = re.fullmatch(r"(\d+)(Mi|Gi|m|g)", value)
    assert m, value
    return int(m.group(1)) * {"mi": 2**20, "gi": 2**30, "m": 2**20, "g": 2**30}[m.group(2).lower()]


def split_image(image: str) -> tuple[str, str]:
    """(repository, digest or tag): a pinned digest identifies the image, the tag next to it is only a label."""
    base, _, digest = image.partition("@")
    repo, _, tag = base.removeprefix("docker.io/").partition(":")
    return repo, digest or tag


@pytest.mark.parametrize("service", sorted(MAP))
def test_workload_matches_compose(rendered, service):
    chart, kind, name, container, ports = MAP[service]
    c = pod_container(rendered[chart], kind, name, container)
    svc = COMPOSE[service]
    assert split_image(c["image"]) == split_image(svc["image"]), "image drift"
    if service == "dagster-daemon":
        assert mem_bytes(c["resources"]["limits"]["memory"]) == mem_bytes(svc["mem_limit"])
    assert mem_bytes(c["resources"]["limits"]["memory"]) == mem_bytes(str(svc["mem_limit"])), "memory limit drift"
    declared = {p["containerPort"] for p in c.get("ports", [])}
    assert {CPORTS[p] for p in ports} <= declared, f"container ports of {service} differ from ports.toml [container]"


def test_requests_never_exceed_limits_and_fit_the_quota(rendered):
    budgets = tomllib.loads((ROOT / "deploy" / "budgets.toml").read_text())
    for chart, docs in rendered.items():
        req = lim = 0
        for d in docs:
            if d["kind"] not in ("Deployment", "StatefulSet"):
                continue
            for c in d["spec"]["template"]["spec"]["containers"]:
                r = mem_bytes(c["resources"]["requests"]["memory"])
                limit = mem_bytes(c["resources"]["limits"]["memory"])
                assert r <= limit, f"{d['metadata']['name']}/{c['name']}"
                req += r
                lim += limit
        assert req <= budgets["k8s"]["requests"][chart] * 2**30, f"{chart}: requests exceed [k8s.requests]"
        assert lim <= budgets["profiles"][chart] * 2**30, f"{chart}: limits exceed [profiles]"


def test_no_container_declares_an_env_name_twice(rendered):
    """Server-side apply rejects duplicate env keys (a chart default plus an extraEnv of the same name)."""
    for chart, docs in rendered.items():
        for d in docs:
            if d["kind"] not in ("Deployment", "StatefulSet", "Job"):
                continue
            spec = d["spec"]["template"]["spec"]
            for c in spec["containers"] + spec.get("initContainers", []):
                names = [e["name"] for e in c.get("env", [])]
                assert len(names) == len(set(names)), f"{chart}/{d['metadata']['name']}/{c['name']}"


def test_uninstall_keeps_the_object_store_volume(rendered):
    """Polaris (in the Postgres volume, which survives an uninstall) points at files in SeaweedFS: both must survive."""
    (pvc,) = [d for d in rendered["core"] if d["kind"] == "PersistentVolumeClaim"]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"
