"""ConfigMaps and Secrets the K8s driver renders from a generated `.env` (scripts/kube/objects.py)."""

import base64
import json
import re
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts import labconfig

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_env  # noqa: E402
import k8s  # noqa: E402
from kube.common import NODE, Refused  # noqa: E402
from kube.objects import jwt_key_pair  # noqa: E402
from kube.scoping import WORKLOAD_SECRETS, secret_name  # noqa: E402


@pytest.fixture(scope="module")
def env_file(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("env")
    assert gen_env.main(["--env", str(tmp / ".env")]) == 0
    return tmp / ".env"


CERT = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"


def node(argv, stdin, timeout):
    """Only `minikube ssh` for the kubelet certificate answers; it ends lines as an ssh terminal does."""
    if argv[0] == "minikube" and "ssh" in argv:
        return 0, CERT.replace("\n", "\r\n") + "\r\n", ""
    return 1, "", ""


def render(env_file, monkeypatch, profiles) -> dict:
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env_file))
    objs = k8s.Cluster(runner=node).config_objects(profiles)
    out = {(o["kind"], o["metadata"]["namespace"], o["metadata"]["name"]): o for o in objs}
    assert len(out) == len(objs), "an object is rendered twice"
    return out


def decoded(secret: dict) -> str:
    return "".join(base64.b64decode(v).decode(errors="replace") for v in secret.get("data", {}).values())


@pytest.mark.parametrize("profiles", [["core"], list(k8s.SUPPORTED)])
def test_no_secret_value_reaches_a_config_map(env_file, monkeypatch, profiles):
    objs = render(env_file, monkeypatch, profiles)
    secret_names = labconfig.secret_names(ROOT)
    secrets = {v for k, v in labconfig.load(ROOT, env_file).items() if k in secret_names and len(v) >= 20}
    assert secrets
    for key, obj in objs.items():
        if key[0] == "ConfigMap":
            text = "".join([*obj.get("data", {}).values(), *obj.get("binaryData", {}).values()])
            assert not [s for s in secrets if s in text], key


def test_only_the_requested_profiles_get_objects(env_file, monkeypatch):
    base = render(env_file, monkeypatch, k8s.normalize_profiles(""))
    assert {ns for _, ns, _ in base} == {"lakehouse-core", "lakehouse-governance"}
    every = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    assert {ns for _, ns, _ in every} == {k8s.ns(p) for p in k8s.SUPPORTED[1:]}  # cert-manager reads none


def test_trino_login_prometheus_trino_job_and_grafana_sso_are_always_on(env_file, monkeypatch):
    o = render(env_file, monkeypatch, k8s.normalize_profiles("obs"))
    trino = o["ConfigMap", "lakehouse-core", "trino-config"]["data"]["config.properties"]
    prometheus = o["ConfigMap", "lakehouse-obs", "lh-obs-prometheus-config"]["data"]["prometheus.yml"]
    assert trino == (ROOT / "deploy/config/trino/config.properties").read_text()
    assert "/etc/prom-secrets/svc-prom.secret" in prometheus and "/tmp/svc-prom" not in prometheus
    assert o["ConfigMap", "lakehouse-obs", "grafana-env"]["data"]["GF_AUTH_GENERIC_OAUTH_ENABLED"] == "true"


def test_prometheus_verifies_the_kubelet_with_the_nodes_certificate(env_file, monkeypatch):
    data = render(env_file, monkeypatch, k8s.normalize_profiles("obs"))[
        "ConfigMap", "lakehouse-obs", "lh-obs-prometheus-config"
    ]["data"]
    jobs = {j["job_name"]: j for j in yaml.safe_load(data["prometheus.yml"])["scrape_configs"]}
    assert jobs["kubelet-cadvisor"]["tls_config"] == {"ca_file": "/etc/config/kubelet.crt", "server_name": NODE}
    assert data["kubelet.crt"] == CERT + "\n"


@pytest.mark.parametrize("answer", ["", "cat: kubelet.crt: No such file", CERT + "\n-----BEGIN PRIVATE KEY-----"])
def test_up_refuses_a_node_answer_that_is_not_only_a_certificate(answer):
    with pytest.raises(Refused):
        k8s.Cluster(runner=lambda *a: (0, answer, "")).kubelet_certificate()


def test_prometheus_cluster_role_reads_no_config_maps_or_secrets():
    chart = ROOT / "deploy/k8s/obs"
    assert yaml.safe_load((chart / "values.yaml").read_text())["prometheus"]["rbac"] == {"create": False}
    text = (chart / "templates/prometheus-rbac.yaml").read_text().replace("{{ .Release.Namespace }}", "lakehouse-obs")
    role, binding = yaml.safe_load_all(text)
    resources = {r for rule in role["rules"] for r in rule.get("resources", [])}
    assert "nodes/metrics" in resources and not resources & {"configmaps", "secrets", "nodes/proxy", "*"}
    assert {v for rule in role["rules"] for v in rule["verbs"]} == {"get", "list", "watch"}
    assert binding["roleRef"]["name"] == role["metadata"]["name"]


# every workload's secret keys, written out apart from scripts/kube/scoping.py so that widening one there fails here
S3 = "S3_ACCESS_KEY S3_SECRET_KEY"
S3_ADMIN = "S3_ADMIN_ACCESS_KEY S3_ADMIN_SECRET_KEY"
PIPELINE = "POLARIS_PIPELINE_CLIENT_SECRET"
BI_OBS_DB = "POSTGRES_PASSWORD SUPERSET_DB_PASSWORD EXPORTER_DB_PASSWORD"
SUPERSET = "SUPERSET_SECRET_KEY SUPERSET_DB_PASSWORD KEYCLOAK_CLIENT_SUPERSET_SECRET"
EXPECTED_KEYS = {
    "core": {
        "flipt": "FLIPT_API_TOKEN",
        "postgres": "POSTGRES_PASSWORD POLARIS_DB_PASSWORD DAGSTER_DB_PASSWORD",
        "polaris-bootstrap": "POLARIS_ROOT_CLIENT_SECRET",
        "polaris-catalog-init": f"POLARIS_ROOT_CLIENT_SECRET POLARIS_DATA_SCIENTIST_CLIENT_SECRET {PIPELINE} "
        f"{S3_ADMIN}",
        "trino": f"{PIPELINE} KEYCLOAK_CLIENT_TRINO_SECRET TRINO_SHARED_SECRET AUDIT_INGEST_TOKEN",
    },
    "etl": {
        "spark": f"{PIPELINE} {S3} SPARK_CONNECT_TOKEN",
        "dagster-daemon": f"DAGSTER_DB_PASSWORD KEYCLOAK_SVC_DAGSTER_SECRET KEYCLOAK_SVC_DBT_SECRET {PIPELINE} {S3} "
        "SPARK_CONNECT_TOKEN REDPANDA_PASSWORD",
        "redpanda": "REDPANDA_PASSWORD",
        "clickstream-producer": "REDPANDA_PASSWORD",
        "dagster-webserver": "DAGSTER_DB_PASSWORD DAGSTER_PROXY_PASSWORD",
        "jupyterlab": f"JUPYTER_TOKEN KEYCLOAK_SVC_NOTEBOOKS_SECRET {PIPELINE} SPARK_CONNECT_TOKEN",
    },
    "governance": {
        "governance-db": "POSTGRES_PASSWORD KEYCLOAK_DB_PASSWORD OPENMETADATA_DB_PASSWORD",
        # plus every secret of the realm, added by the test
        "keycloak": "KEYCLOAK_ADMIN_PASSWORD KEYCLOAK_DB_PASSWORD",
        "openmetadata": "OPENMETADATA_DB_PASSWORD OPENMETADATA_FERNET_KEY OPENSEARCH_PASSWORD",
        "opensearch": "OPENSEARCH_PASSWORD",
        "audit-writer": "AUDIT_INGEST_TOKEN KEYCLOAK_SVC_AUDIT_WRITER_SECRET",
        "oauth2-proxy-dagster": "DAGSTER_PROXY_PASSWORD",
        "openmetadata-ingestion": "KEYCLOAK_SVC_E2E_SECRET KEYCLOAK_SVC_OM_INGEST_SECRET SUPERSET_OM_PASSWORD "
        "DAGSTER_PROXY_PASSWORD",
    },
    "bi": {
        "bi-db": BI_OBS_DB,
        "cube": "CUBE_API_SECRET CUBE_SQL_PASSWORD KEYCLOAK_SVC_CUBE_SECRET AI_AGENT_JWT_SECRET",
        "superset-init": f"{SUPERSET} SUPERSET_ADMIN_PASSWORD SUPERSET_OM_PASSWORD CUBE_SQL_PASSWORD",
        "superset": SUPERSET,
    },
    "ai": {
        "ai-db": "POSTGRES_PASSWORD RAG_DB_PASSWORD",
        "rag-index": "RAG_DB_PASSWORD",
        "chat": "RAG_DB_PASSWORD AI_AGENT_JWT_SECRET KEYCLOAK_CLIENT_CHAT_SECRET LANGSMITH_API_KEY ANTHROPIC_API_KEY",
    },
    "obs": {
        "obs-db": BI_OBS_DB,
        "grafana": "KEYCLOAK_CLIENT_GRAFANA_SECRET",
        "postgres-exporter": "EXPORTER_DB_PASSWORD",
        "dagster-exporter": "KEYCLOAK_SVC_EXPORTER_SECRET DAGSTER_PROXY_PASSWORD",
    },
}


def test_each_workload_gets_exactly_its_own_secret_keys(env_file, tmp_path, monkeypatch):
    env = tmp_path / ".env"  # with the user's own API key, so that the optional keys are rendered too
    env.write_text(env_file.read_text() + "\nANTHROPIC_API_KEY=user-key\n")
    objs = render(env, monkeypatch, list(k8s.SUPPORTED))
    realm = (ROOT / "deploy/config/keycloak/realm.json").read_text()
    realm_secrets = {n for n in re.findall(r"\$\{([A-Z0-9_]+)\}", realm) if n in labconfig.secret_names(ROOT)}
    expected = {
        (k8s.ns(p), f"lakehouse-{w}"): set(keys.split()) for p, ws in EXPECTED_KEYS.items() for w, keys in ws.items()
    }
    expected["lakehouse-governance", "lakehouse-keycloak"] |= realm_secrets
    rendered = {
        (ns, name): set(o["data"])
        for (kind, ns, name), o in objs.items()
        if kind == "Secret" and name.startswith("lakehouse-")
    }
    assert rendered == expected


def test_every_scoped_secret_is_declared_and_in_a_new_env(env_file):
    listed = {k for p in WORKLOAD_SECRETS.values() for keys in p.values() for k in keys}
    assert listed <= labconfig.secret_names(ROOT)
    values = labconfig.load(ROOT, env_file)
    assert {k for k in listed if k not in values} <= {"ANTHROPIC_API_KEY"}  # the user's own, not in a new .env


def test_every_portal_and_realm_variable_is_declared():
    declared = {*labconfig.defaults(ROOT), *labconfig.read_secrets(ROOT)}
    services = tomllib.loads((ROOT / "deploy/config/portal/services.toml").read_text())
    named = {v for items in services.values() if isinstance(items, list) for i in items for v in i.get("vars", [])}
    realm = (ROOT / "deploy/config/keycloak/realm.json").read_text()
    named |= set(re.findall(r"\$\{([A-Z0-9_]+)\}", realm))
    assert named and named <= declared, named - declared


def test_no_setting_is_named_like_a_secret():
    """A [settings] value goes to a ConfigMap; a secret belongs in secrets.toml."""
    settings, flags = labconfig.read_settings(ROOT)
    assert not [n for n in (*settings, *flags) if re.search(r"(SECRET|PASSWORD|TOKEN|_KEY)(_|$)", n)]


@pytest.mark.parametrize("profile", k8s.SUPPORTED)
def test_charts_read_only_the_secrets_of_the_workload(profile):
    values = yaml.safe_load((ROOT / "deploy/k8s" / profile / "values.yaml").read_text())
    namespaces = {k8s.ns(p) for p in k8s.SUPPORTED}
    names = lambda node: set(re.findall(r"lakehouse-(?!env\b)[a-z0-9-]+", yaml.safe_dump(node))) - namespaces  # noqa: E731
    assert names(values) == {secret_name(w) for w in WORKLOAD_SECRETS[profile]}
    for name, workload in values.get("workloads", {}).items():
        assert names(workload) == ({secret_name(name)} if name in WORKLOAD_SECRETS[profile] else set()), name
        for env in workload.get("env", []):
            ref = env.get("valueFrom", {}).get("secretKeyRef", {})
            if ref.get("name") == secret_name(name):
                assert ref["key"] in WORKLOAD_SECRETS[profile][name]


def test_up_renders_no_key_and_clients_get_the_ca_certificate_only(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    assert not [k for k, o in objs.items() if k[0] == "Secret" and "PRIVATE KEY" in decoded(o)]
    assert not [n for _, _, n in objs if n.startswith("trino-") and n != "trino-config"]  # cert-manager's, or later
    trust = k8s.Cluster().trust_objects(list(k8s.SUPPORTED), "-----BEGIN CERTIFICATE-----\n")
    assert [set(o["data"]) for o in trust] == [{"ca.pem"}] * len(trust)
    trusted = {o["metadata"]["namespace"] for o in trust}
    assert trusted == {k8s.ns(p) for p in ("etl", "governance", "bi", "obs")}
    for profile in k8s.SUPPORTED:  # a namespace holds the certificate exactly when a chart mounts it
        chart = (ROOT / "deploy/k8s" / profile / "values.yaml").read_text()
        assert ("secretName: trino-ca" in chart) == (k8s.ns(profile) in trusted), profile


def test_each_oauth2_proxy_gets_its_own_client_and_cookie_secret(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, ["core", "governance"])
    values = labconfig.load(ROOT, env_file)
    for who, var in (("dagster", "DAGSTER"), ("jupyter", "JUPYTER")):
        secret = objs["Secret", "lakehouse-governance", f"oauth2-proxy-{who}"]
        assert values[f"KEYCLOAK_CLIENT_{var}_PROXY_SECRET"] in decoded(secret)
        assert values[f"OAUTH2_PROXY_{var}_COOKIE_SECRET"] in decoded(secret)
        env = objs["ConfigMap", "lakehouse-governance", f"oauth2-proxy-{who}-env"]["data"]
        assert env["OAUTH2_PROXY_ALLOWED_ROLES"] == "data_engineer"
        assert env["OAUTH2_PROXY_COOKIE_EXPIRE"] == "10h"


def test_the_jwt_key_pair_is_a_new_matching_der_pair(tmp_path):
    first, second = jwt_key_pair(), jwt_key_pair()
    assert set(first) == {"private_key.der", "public_key.der"} and first != second
    (tmp_path / "private.der").write_bytes(first["private_key.der"])
    args = ["openssl", "pkey", "-inform", "DER", "-in", str(tmp_path / "private.der"), "-pubout", "-outform", "DER"]
    assert subprocess.run(args, check=True, capture_output=True).stdout == first["public_key.der"]


def test_only_polaris_signs_as_the_s3_admin_and_the_client_key_cannot_reach_the_warehouse(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, ["core"])
    decode = lambda name, key: base64.b64decode(objs["Secret", k8s.ns("core"), name]["data"][key]).decode()  # noqa: E731
    config = json.loads(decode("seaweedfs-s3-config", "seaweedfs_s3_config"))
    identities = {i["name"]: i for i in config["identities"]}
    values = labconfig.load(ROOT, env_file)
    admin, client = identities["polaris"], identities["lab"]
    assert "Admin" in admin["actions"]
    assert client["credentials"][0]["accessKey"] == values["S3_ACCESS_KEY"] != values["S3_ADMIN_ACCESS_KEY"]
    assert {a.split(":", 1)[1] for a in client["actions"]} == {"landing", "checkpoints"}
    assert decode("polaris-storage", "awsAccessKeyId") == values["S3_ADMIN_ACCESS_KEY"]
