"""ConfigMaps and Secrets the K8s driver renders from a generated `.env` (scripts/kube/objects.py)."""

import base64
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_env  # noqa: E402
import k8s  # noqa: E402
from kube.objects import jwt_key_pair  # noqa: E402
from kube.scoping import WORKLOAD_SECRETS, secret_name  # noqa: E402


@pytest.fixture(scope="module")
def env_file(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("env")
    assert gen_env.main(["--env", str(tmp / ".env"), "--tls-dir", str(tmp / "tls")]) == 0
    return tmp / ".env"


def render(env_file, monkeypatch, profiles) -> dict:
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env_file))
    objs = k8s.Cluster(runner=lambda *a: (1, "", "")).config_objects(profiles)
    out = {(o["kind"], o["metadata"]["namespace"], o["metadata"]["name"]): o for o in objs}
    assert len(out) == len(objs), "an object is rendered twice"
    return out


def decoded(secret: dict) -> str:
    return "".join(base64.b64decode(v).decode(errors="replace") for v in secret.get("data", {}).values())


@pytest.mark.parametrize("profiles", [["core"], list(k8s.SUPPORTED)])
def test_no_secret_value_reaches_a_config_map(env_file, monkeypatch, profiles):
    objs = render(env_file, monkeypatch, profiles)
    secrets = {v for k, v in k8s.read_env(env_file).items() if k8s.is_secret_key(k) and len(v) >= 20}
    assert secrets
    for key, obj in objs.items():
        if key[0] == "ConfigMap":
            text = "".join([*obj.get("data", {}).values(), *obj.get("binaryData", {}).values()])
            assert not [s for s in secrets if s in text], key


def test_only_the_requested_profiles_get_objects(env_file, monkeypatch):
    assert {ns for _, ns, _ in render(env_file, monkeypatch, ["core"])} == {"lakehouse-core"}
    every = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    assert {ns for _, ns, _ in every} == {k8s.ns(p) for p in k8s.SUPPORTED}


def test_governance_switches_trino_prometheus_and_grafana_to_oauth(env_file, monkeypatch):
    def view(profiles):
        o = render(env_file, monkeypatch, profiles)
        trino = o["ConfigMap", "lakehouse-core", "trino-config"]["data"]
        prometheus = o["ConfigMap", "lakehouse-obs", "lh-obs-prometheus-config"]["data"]["prometheus.yml"]
        grafana = o["ConfigMap", "lakehouse-obs", "grafana-env"]["data"]
        return trino["config.properties"], prometheus, grafana["GF_AUTH_GENERIC_OAUTH_ENABLED"]

    config, prometheus, oauth = view(["core", "obs"])
    assert oauth == "false" and "svc-prom.secret" not in prometheus
    assert config == (ROOT / "deploy/config/trino/config.none.properties").read_text()
    config, prometheus, oauth = view(["core", "governance", "obs"])
    assert oauth == "true" and "/etc/prom-secrets/svc-prom.secret" in prometheus and "/tmp/svc-prom" not in prometheus
    assert config == (ROOT / "deploy/config/trino/config.oauth2.properties").read_text()


def keys_of(secret: dict) -> set[str]:
    return set(secret["data"])


def test_jupyterlab_gets_its_own_credentials_and_nothing_else(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    assert keys_of(objs["Secret", "lakehouse-etl", "lakehouse-jupyterlab"]) == {
        "JUPYTER_TOKEN",
        "KEYCLOAK_SVC_NOTEBOOKS_SECRET",
        "POLARIS_PIPELINE_CLIENT_SECRET",
        "S3_ACCESS_KEY",
        "S3_SECRET_KEY",
    }


def test_no_secret_holds_every_key_and_the_admin_passwords_stay_with_their_users(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    holders = lambda key: {n for (kind, _, n), o in objs.items() if kind == "Secret" and key in o["data"]}  # noqa: E731
    assert not [k for k in objs if k[2] == "lakehouse-secrets"]
    assert holders("POSTGRES_PASSWORD") == {
        f"lakehouse-{w}" for w in ("postgres", "governance-db", "bi-db", "obs-db", "ai-db")
    }
    assert holders("KEYCLOAK_ADMIN_PASSWORD") == {"lakehouse-keycloak"}
    assert holders("LANGSMITH_API_KEY") == {"lakehouse-chat"}


def test_every_listed_key_exists_in_env(env_file):
    listed = {k for p in WORKLOAD_SECRETS.values() for keys in p.values() for k in keys}
    values = k8s.read_env(env_file)
    assert {k for k in listed if k not in values} <= {"ANTHROPIC_API_KEY"}  # the user's own, not in .env.example
    assert all(k8s.is_secret_key(k) for k in listed)


def test_keycloak_gets_every_secret_of_the_realm(env_file):
    realm = (ROOT / "deploy/config/keycloak/realm.json").read_text()
    placeholders = {n for n in re.findall(r"\$\{([A-Z0-9_]+)\}", realm) if k8s.is_secret_key(n)}
    keys = set(WORKLOAD_SECRETS["governance"]["keycloak"])
    assert keys == placeholders | {"KEYCLOAK_ADMIN_PASSWORD", "KEYCLOAK_DB_PASSWORD"}


@pytest.mark.parametrize("profile", k8s.SUPPORTED)
def test_charts_read_only_the_secrets_of_the_workload(profile):
    values = yaml.safe_load((ROOT / "deploy/k8s" / profile / "values.yaml").read_text())
    namespaces = {k8s.ns(p) for p in k8s.SUPPORTED}
    names = lambda node: set(re.findall(r"lakehouse-(?!env\b)[a-z-]+", yaml.safe_dump(node))) - namespaces  # noqa: E731
    assert names(values) == {secret_name(w) for w in WORKLOAD_SECRETS[profile]}
    for name, workload in values.get("workloads", {}).items():
        assert names(workload) == ({secret_name(name)} if name in WORKLOAD_SECRETS[profile] else set()), name
        for env in workload.get("env", []):
            ref = env.get("valueFrom", {}).get("secretKeyRef", {})
            if ref.get("name") == secret_name(name):
                assert ref["key"] in WORKLOAD_SECRETS[profile][name]


def test_only_trino_holds_the_private_key_and_clients_get_the_certificate(env_file, monkeypatch):
    tls = ROOT / "deploy/config/trino/tls"
    contents = {tls / "trino.pem": "CERTIFICATE\nPRIVATE KEY\n", tls / "ca.pem": "CERTIFICATE\n"}
    exists, read_text = Path.exists, Path.read_text
    monkeypatch.setattr(Path, "exists", lambda p: p in contents or exists(p))
    monkeypatch.setattr(Path, "read_text", lambda p, *a, **k: contents[p] if p in contents else read_text(p, *a, **k))
    objs = render(env_file, monkeypatch, list(k8s.SUPPORTED))
    with_key = [k for k, o in objs.items() if k[0] == "Secret" and "PRIVATE KEY" in decoded(o)]
    assert with_key == [("Secret", "lakehouse-core", "trino-tls")]
    assert {ns for _, ns, n in objs if n == "trino-ca"} == {k8s.ns(p) for p in ("etl", "governance", "bi", "obs")}
    for profile in k8s.SUPPORTED:  # a namespace holds the certificate exactly when a chart mounts it
        chart = (ROOT / "deploy/k8s" / profile / "values.yaml").read_text()
        assert ("secretName: trino-ca" in chart) == (("Secret", k8s.ns(profile), "trino-ca") in objs), profile


def test_each_oauth2_proxy_gets_its_own_client_and_cookie_secret(env_file, monkeypatch):
    objs = render(env_file, monkeypatch, ["core", "governance"])
    values = k8s.read_env(env_file)
    for who, var in (("dagster", "DAGSTER"), ("jupyter", "JUPYTER")):
        secret = objs["Secret", "lakehouse-governance", f"oauth2-proxy-{who}"]
        assert values[f"KEYCLOAK_CLIENT_{var}_PROXY_SECRET"] in decoded(secret)
        assert values[f"OAUTH2_PROXY_{var}_COOKIE_SECRET"] in decoded(secret)


def test_the_jwt_key_pair_is_a_new_matching_der_pair(tmp_path):
    first, second = jwt_key_pair(), jwt_key_pair()
    assert set(first) == {"private_key.der", "public_key.der"} and first != second
    (tmp_path / "private.der").write_bytes(first["private_key.der"])
    args = ["openssl", "pkey", "-inform", "DER", "-in", str(tmp_path / "private.der"), "-pubout", "-outform", "DER"]
    assert subprocess.run(args, check=True, capture_output=True).stdout == first["public_key.der"]
