"""Drift test (ADR-0011 s3): chart values hold images, limits and ports. Image tags are checked against IMAGES in
scripts/k8s.py and the Dockerfile FROM lines, container ports against deploy/ports.toml and limits against
deploy/budgets.toml. The rendered checks need helm and the fetched chart archives (`make deps`); they are skipped
without them, so a plain `make check` stays offline. The CI chart job runs them after `make deps`."""

import re
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from ingestion.clickstream import KAFKA_USER
from scripts import k8s
from scripts.kube.scoping import WORKLOAD_SECRETS, secret_name

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "deploy" / "k8s"
CPORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())["container"]
BUDGETS = tomllib.loads((ROOT / "deploy" / "budgets.toml").read_text())
# images named after the product of their FROM line: the tag starts with the base image's version
VERSIONED_BASES = ("postgres", "spark", "superset")

# workload -> (chart, kind, rendered name, container name or None for the first, ports.toml [container] names)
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
    "portal": ("core", "Deployment", "portal", None, ["portal", "om-proxy"]),
    "polaris-console": ("core", "Deployment", "polaris-console", None, ["polaris-console"]),
    "flipt": ("core", "StatefulSet", "flipt", None, ["flipt"]),
    "oauth2-proxy-flipt": ("core", "Deployment", "oauth2-proxy-flipt", None, ["oauth2-proxy"]),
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
CHARTS = ("cert-manager", "core", "etl", "governance", "bi", "ai", "obs")

needs_charts = pytest.mark.skipif(
    not shutil.which("helm") or not all(list((K8S / c / "charts").glob("*.tgz")) for c in CHARTS),
    reason="needs helm and `make deps`",
)


def render(chart: str, *extra: str) -> list[dict]:
    args = ["helm", "template", f"lh-{chart}", str(K8S / chart), "-n", f"lakehouse-{chart}", "--skip-tests", *extra]
    if chart == "core":
        args += ["--set-file", f"trino.catalogs.lakehouse={ROOT}/deploy/config/trino/catalog/catalog.properties.tmpl"]
    p = subprocess.run(args, capture_output=True, text=True, check=False)
    assert p.returncode == 0, p.stderr[-800:]
    return [d for d in yaml.safe_load_all(p.stdout) if d]


@pytest.fixture(scope="module")
def rendered():
    return {
        "core": render("core"),
        "etl": render("etl", "--set", "workloads.clickstream-producer.enabled=true"),
        "governance": render("governance", "--set", "workloads.openmetadata-ingestion.enabled=true"),
        **{c: render(c) for c in ("cert-manager", "bi", "ai", "obs")},
    }


def pod_container(docs, kind, name, container):
    (doc,) = [d for d in docs if d["kind"] == kind and d["metadata"]["name"] == name]
    cs = doc["spec"]["template"]["spec"]["containers"]
    return cs[0] if container is None else next(c for c in cs if c["name"] == container)


def mem_bytes(value: str) -> int:
    m = re.fullmatch(r"(\d+)(Mi|Gi|m|g)", value)
    assert m, value
    return int(m.group(1)) * {"mi": 2**20, "gi": 2**30, "m": 2**20, "g": 2**30}[m.group(2).lower()]


def workloads(docs):
    return [d for d in docs if d["kind"] in ("Deployment", "StatefulSet", "Job")]


def containers(doc):
    spec = doc["spec"]["template"]["spec"]
    return spec["containers"], spec.get("initContainers", [])


@pytest.mark.parametrize("tag", sorted(k8s.IMAGES))
def test_dockerfile_from_lines_are_pinned_and_match_the_image_tag(tag):
    context, dockerfile, _ = k8s.IMAGES[tag]
    assert (ROOT / context).is_dir()
    froms = re.findall(r"^FROM (\S+)", (ROOT / dockerfile).read_text(), re.M)
    assert froms and all(re.search(r":[^@]+@sha256:[0-9a-f]{64}$", f) for f in froms), froms
    name, version = tag.removeprefix("lakehouse/").split(":")
    if name in VERSIONED_BASES:
        repo, base_version = froms[-1].partition("@")[0].split(":")
        assert repo.rsplit("/", 1)[-1] == name
        assert base_version.split("-")[0] == version.split("-")[0], f"{tag} is built on {froms[-1]}"


@needs_charts
def test_built_images_are_in_images_and_upstream_images_are_digest_pinned(rendered):
    used = {}
    for chart, docs in rendered.items():
        for d in workloads(docs):
            for c in [c for group in containers(d) for c in group]:
                image = c["image"]
                if image.startswith("lakehouse/"):
                    assert image in k8s.IMAGES, f"{d['metadata']['name']}: {image} is not built by scripts/k8s.py"
                    used.setdefault(image, set()).add(chart)
                else:
                    assert re.search(r"@sha256:[0-9a-f]{64}$", image), f"{d['metadata']['name']}: {image}"
    for tag, (_, _, profile) in k8s.IMAGES.items():
        assert profile in used.get(tag, set()), f"{tag} is not used by the {profile} chart"


@needs_charts
@pytest.mark.parametrize("workload", sorted(MAP))
def test_container_ports_match_ports_toml(rendered, workload):
    chart, kind, name, container, ports = MAP[workload]
    c = pod_container(rendered[chart], kind, name, container)
    declared = {p["containerPort"] for p in c.get("ports", [])}
    assert {CPORTS[p] for p in ports} <= declared, f"container ports of {workload} differ from ports.toml [container]"


@needs_charts
def test_only_the_login_proxy_exposes_the_dagster_webserver(rendered):
    """The webserver has no login (ADR-0013): it listens on loopback, and the proxy takes the Service port."""
    web = pod_container(rendered["etl"], "Deployment", "dagster-webserver", "dagster-webserver")
    command = dict(zip(web["command"][1::2], web["command"][2::2], strict=True))
    assert command["--host"] == "127.0.0.1"
    conf = (ROOT / "deploy/config/dagster/proxy.nginx.conf").read_text()
    assert f"listen {CPORTS['dagster']};" in conf
    assert set(re.findall(r"proxy_pass http://127\.0\.0\.1:(\d+)", conf)) == {command["--port"]}
    proxy = pod_container(rendered["etl"], "Deployment", "dagster-webserver", "login-proxy")
    assert [e["name"] for e in proxy["env"]] == ["DAGSTER_PROXY_PASSWORD"]
    # the webserver itself takes no whole Secret, so it never sees the proxy password
    assert not [e for e in web["envFrom"] if "secretRef" in e]
    assert [e["name"] for e in web["env"]] == ["DAGSTER_DB_PASSWORD"]


@needs_charts
def test_servers_on_localhost_accept_the_cookies_of_every_ui(rendered):
    """#424, #434: cookies ignore the port, so one header line carries them all, and these servers allow only 8 KiB."""
    conf = (ROOT / "deploy/config/dagster/proxy.nginx.conf").read_text()
    assert "large_client_header_buffers 4 32k;" in conf
    assert 'proxy_set_header Cookie "";' in conf
    server = pod_container(rendered["governance"], "Deployment", "openmetadata", None)
    assert {"name": "SERVER_MAX_REQUEST_HEADER_SIZE", "value": "32KiB"} in server["env"]
    chat = pod_container(rendered["ai"], "Deployment", "chat", None)
    assert {"name": "WEBSOCKETS_MAX_LINE_LENGTH", "value": "32768"} in chat["env"]


@needs_charts
def test_only_the_auth_proxy_exposes_opensearch(rendered):
    """OpenSearch has no login (ADR-0013): it listens on loopback, and the proxy takes the Service port."""
    server = pod_container(rendered["governance"], "StatefulSet", "opensearch", None)
    env = {e["name"]: e.get("value") for e in server["env"]}
    assert env["network.host"] == "127.0.0.1"
    conf = (ROOT / "deploy/config/opensearch/proxy.nginx.conf").read_text()
    port = tomllib.loads((ROOT / "deploy/ports.toml").read_text())["container_internal"]["opensearch"]
    assert f"listen {port};" in conf
    assert re.findall(r"proxy_pass http://127\.0\.0\.1:(\d+)", conf) == [env["http.port"]]
    assert "auth_basic_user_file" in conf
    proxy = pod_container(rendered["governance"], "StatefulSet", "opensearch", "auth-proxy")
    assert [e["name"] for e in proxy["env"]] == ["OPENSEARCH_PASSWORD"]
    # the kubelet cannot reach loopback: the pod is ready only when the sidecar reaches OpenSearch
    assert proxy["readinessProbe"]["exec"]["command"][-1] == env["http.port"]


@needs_charts
def test_redpanda_asks_for_the_one_account_on_both_apis(rendered):
    """ADR-0013: SASL on the Kafka API and a login on the admin API, with the account the clients use."""
    conf = (ROOT / "deploy/config/redpanda/bootstrap.yaml").read_text()
    assert re.search(r"^enable_sasl: true\b", conf, re.M)
    assert re.search(r"^admin_api_require_auth: true\b", conf, re.M)
    assert re.search(rf"^superusers: \[{KAFKA_USER}\]", conf, re.M)
    broker = pod_container(rendered["etl"], "StatefulSet", "redpanda", None)
    env = {e["name"]: e.get("value") for e in broker["env"]}
    assert env["RP_BOOTSTRAP_USER"] == f"{KAFKA_USER}:$(REDPANDA_PASSWORD):SCRAM-SHA-256"
    assert (env["RPK_USER"], env["RPK_PASS"]) == (KAFKA_USER, "$(REDPANDA_PASSWORD)")
    assert "/etc/redpanda/.bootstrap.yaml" in [m["mountPath"] for m in broker["volumeMounts"]]


@needs_charts
def test_requests_never_exceed_limits_and_fit_the_quota(rendered):
    """The quota counts every pod that has not finished: the long-running ones plus, at worst, the largest Job.
    core is the exception: a fresh install creates both Polaris Jobs together."""
    for chart, docs in rendered.items():
        req = lim = job = jobs = 0
        for d in workloads(docs):
            for c in containers(d)[0]:
                r = mem_bytes(c["resources"]["requests"]["memory"])
                limit = mem_bytes(c["resources"]["limits"]["memory"])
                assert r <= limit, f"{d['metadata']['name']}/{c['name']}"
                if d["kind"] == "Job":
                    job = max(job, limit)
                    jobs += limit
                else:
                    req, lim = req + r, lim + limit
        assert req <= BUDGETS["k8s"]["requests"][chart] * 2**30, f"{chart}: requests exceed [k8s.requests]"
        peak = lim + (jobs if chart == "core" else job)
        assert peak <= BUDGETS["profiles"][chart] * 2**30, f"{chart}: limits exceed [profiles]"


@needs_charts
def test_the_ingestion_job_is_on_demand_and_its_request_fits_beside_the_running_pods(rendered):
    """`make up` must not start it, and the quota counts its request while `make metadata-ingest` runs it."""
    name = "openmetadata-ingestion"
    assert name not in [d["metadata"]["name"] for d in render("governance")]
    req = 0
    for d in workloads(rendered["governance"]):
        if d["kind"] != "Job" or d["metadata"]["name"] == name:
            req += sum(mem_bytes(c["resources"]["requests"]["memory"]) for c in containers(d)[0])
    assert req <= BUDGETS["k8s"]["requests"]["governance"] * 2**30


@needs_charts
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


@needs_charts
def test_every_mounted_or_referenced_secret_belongs_to_the_workload_or_its_service(rendered):
    """Also the pods of upstream charts, which tests/unit/test_kube_objects.py cannot see without helm."""
    services = {
        "cert-manager": set(),
        "core": {"polaris-persistence", "polaris-storage", "polaris-token-keys", "seaweedfs-s3-config", "trino-cert"}
        | {"oauth2-proxy-portal", "oauth2-proxy-flipt"},
        "etl": {"trino-ca"},
        "governance": {"trino-ca", "openmetadata-oidc", "openmetadata-jwt-keys"}
        | {"oauth2-proxy-dagster", "oauth2-proxy-jupyter"},
        "bi": {"trino-ca"},
        "ai": set(),
        "obs": {"trino-ca", "svc-prom", "grafana-admin"},
    }
    for chart, docs in rendered.items():
        chart_made = {d["metadata"]["name"] for d in docs if d["kind"] == "Secret"}
        for d in workloads(docs):
            spec = d["spec"]["template"]["spec"]
            name = d["metadata"]["name"]
            workload = "trino" if name == "trino-coordinator" else name
            own = {secret_name(workload)} if workload in WORKLOAD_SECRETS[chart] else set()
            used = {v["secret"]["secretName"] for v in spec.get("volumes") or [] if "secret" in v}
            for c in spec["containers"] + (spec.get("initContainers") or []):
                used |= {e["secretRef"]["name"] for e in c.get("envFrom") or [] if "secretRef" in e}
                refs = [e.get("valueFrom", {}).get("secretKeyRef") for e in c.get("env") or []]
                used |= {r["name"] for r in refs if r}
                for r in filter(None, refs):
                    if r["name"] in own:
                        assert r["key"] in WORKLOAD_SECRETS[chart][workload], (name, r)
            assert used <= own | services[chart] | chart_made, (chart, name, used)


@needs_charts
def test_uninstall_keeps_the_object_store_volume(rendered):
    """Polaris (in the Postgres volume, which survives an uninstall) points at files in SeaweedFS: both must survive."""
    (pvc,) = [d for d in rendered["core"] if d["kind"] == "PersistentVolumeClaim"]
    assert pvc["metadata"]["annotations"]["helm.sh/resource-policy"] == "keep"


@needs_charts
def test_openmetadata_takes_its_signing_key_and_host_ports_from_outside_the_chart(rendered):
    """#303: not the key pair in the image. #305: the URLs follow the port settings the realm redirect uses."""
    pod = next(
        d for d in rendered["governance"] if d["kind"] == "Deployment" and d["metadata"]["name"] == "openmetadata"
    )["spec"]["template"]["spec"]
    assert {"name": "jwt-keys", "secret": {"secretName": "openmetadata-jwt-keys"}} in pod["volumes"]
    (server,) = pod["containers"]
    assert "wait-keycloak" in [c["name"] for c in pod["initContainers"]]  # without it, a restart can lose SSO
    assert "/etc/openmetadata/jwt" in [m["mountPath"] for m in server["volumeMounts"]]
    env = {e["name"]: e.get("value", "") for e in server["env"]}
    for name in ("AUTHENTICATION_CALLBACK_URL", "OIDC_CALLBACK", "OIDC_SERVER_URL", "SERVER_HOST_API_URL"):
        assert env[name].startswith("http://localhost:$(PORT_OPENMETADATA)"), name
    assert env["AUTHENTICATION_AUTHORITY"].startswith("http://localhost:$(PORT_KEYCLOAK)/")
    values = (ROOT / "deploy/k8s/governance/values.yaml").read_text()
    assert not re.findall(r"localhost:\d", values)


@needs_charts
def test_openmetadata_encrypts_with_our_fernet_key_not_the_charts(rendered):
    """#325: the chart's default key is public. Every container that gets a key gets the one of our Secret."""
    docs = rendered["governance"]
    assert not [d for d in docs if d["kind"] == "Secret" and "FERNET_KEY" in (d.get("data") or {})]
    pod = next(d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "openmetadata")
    spec = pod["spec"]["template"]["spec"]
    ours = {"name": secret_name("openmetadata"), "key": "OPENMETADATA_FERNET_KEY"}
    migrate, server = (
        next(c for c in spec[kind] if c["image"].startswith("openmetadata/server"))
        for kind in ("initContainers", "containers")
    )
    for container in (migrate, server):
        refs = [e["valueFrom"]["secretKeyRef"] for e in container["env"] if e["name"] == "FERNET_KEY"]
        assert refs == [ours], container["name"]
