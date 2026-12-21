"""ConfigMaps and Secrets the K8s driver renders from a generated `.env` (scripts/kube/objects.py)."""

import base64
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import gen_env  # noqa: E402
import k8s  # noqa: E402
from kube.objects import jwt_key_pair  # noqa: E402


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
