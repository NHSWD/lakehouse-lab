"""scripts/labconfig.py: one loader for ports, settings, flags and `.env` (#456)."""

from pathlib import Path

import pytest

from scripts import gen_env, k8s, labconfig
from scripts.kube.config import labflipt
from scripts.kube.portal import catalogue

ROOT = Path(__file__).resolve().parents[2]
DEFAULTS = labconfig.defaults()


def env(tmp_path, text: str) -> Path:
    path = tmp_path / ".env"
    path.write_text(text)
    return path


def test_no_env_file_gives_ports_settings_flags_and_derived_values(tmp_path):
    values = labconfig.load(env_file=tmp_path / "none")
    assert values["PORT_TRINO"] == "8090" and values["CPORT_TRINO"] == "8080"
    assert values["TRINO_PORT"] == "8080" and values["SPARK_REMOTE"] == "sc://spark:15002"
    assert values["TRINO_HTTP_PORT"] == "8080"
    assert not set(labflipt.LIVE) & set(values)  # the services read these from Flipt


def test_the_env_file_holds_secrets_only_and_the_shell_sets_nothing(tmp_path, monkeypatch):
    for name, value in {"PORT_TRINO": "9000", "S3_REGION": "c", "POSTGRES_PASSWORD": "shell"}.items():
        monkeypatch.setenv(name, value)
    values = labconfig.load(env_file=env(tmp_path, "# mine\nPOSTGRES_PASSWORD=file\n"))
    assert values["POSTGRES_PASSWORD"] == "file" and values["PORT_TRINO"] == "8090"
    assert values["S3_REGION"] == DEFAULTS["S3_REGION"] and "ANTHROPIC_API_KEY" not in values


def test_every_declared_secret_is_accepted(tmp_path):
    path = env(tmp_path, "".join(f"{n}=1\n" for n in labconfig.read_secrets(ROOT)))
    assert labconfig.load(env_file=path)["ANTHROPIC_API_KEY"] == "1"


@pytest.mark.parametrize(
    "name", ["PORT_TRINO", "PORT_OLLAMA", "S3_REGION", "LANGSMITH_TRACING", "AI_LLM_PROVIDER", "TRINO_HSOT", "FLIPT"]
)
def test_any_other_line_is_refused_naming_the_file_and_the_line_and_no_value(tmp_path, name):
    path = env(tmp_path, f"POSTGRES_PASSWORD=x\n{name}=hidden-value\n")
    with pytest.raises(ValueError, match=rf"only secrets.*Remove: {name} \(line 2\)") as e:
        labconfig.load(env_file=path)
    assert str(path) in str(e.value) and "hidden-value" not in str(e.value)


@pytest.mark.parametrize(
    "text",
    [
        "[other]\n",
        "[settings]\nPORT_X = '1'\n",
        "[flags.A]\ndefault = 'x'\nallowed = ['y']\nabout = ''\n",
        "[flags.A]\ndefault = 'x'\n",
    ],
)
def test_a_wrong_settings_file_is_refused_naming_it(tmp_path, text):
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "settings.toml").write_text(text)
    with pytest.raises(ValueError, match="settings.toml"):
        labconfig.read_settings(tmp_path)


@pytest.mark.parametrize(
    "entry",
    [
        'A = { kind = "hidden-value", about = "x" }',
        'A = { about = "x" }',
        'A = { kind = "password" }',
        'A = { kind = "password", about = "" }',
        'A = { kind = "password", about = "x", value = "hidden-value" }',
        'A = { kind = "password", about = "x", public = "hidden-value" }',
        'A = { kind = "user-supplied", about = "x", add_to_existing = true }',
        'A = "hidden-value"',
        'PORT_A = { kind = "password", about = "x" }',
        'CPORT_A = { kind = "password", about = "x" }',
        'S = { kind = "password", about = "x" }',
        'F = { kind = "password", about = "x" }',
        'a = { kind = "password", about = "x" }',
        "[other]",
    ],
)
def test_a_wrong_secrets_file_is_refused_naming_it_and_no_value(tmp_path, entry):
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "settings.toml").write_text(
        '[settings]\nS = "1"\n[flags.F]\ndefault = "a"\nallowed = ["a"]\nabout = ""\n'
    )
    (tmp_path / "deploy" / "secrets.toml").write_text(f"[secrets]\n{entry}\n")
    with pytest.raises(ValueError, match="secrets.toml") as e:
        labconfig.read_secrets(tmp_path)
    assert "hidden-value" not in str(e.value)


def test_an_undeclared_secret_in_the_env_file_is_refused(tmp_path):
    with pytest.raises(ValueError, match="only secrets.*NEW_PASSWORD"):
        labconfig.load(env_file=env(tmp_path, "NEW_PASSWORD=x\n"))


def render(path: Path, monkeypatch) -> dict:
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(path))
    cert = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    cluster = k8s.Cluster(runner=lambda argv, stdin, timeout: (0, cert, ""))
    return {
        (o["kind"], o["metadata"]["namespace"], o["metadata"]["name"]): o.get("data")
        for o in cluster.config_objects(list(k8s.SUPPORTED))
    }


def test_a_secrets_only_env_file_renders_the_configuration(tmp_path, monkeypatch):
    slim = tmp_path / "slim.env"
    assert gen_env.main(["--env", str(slim)]) == 0
    plain = render(slim, monkeypatch)["ConfigMap", "lakehouse-core", "lakehouse-env"]
    assert plain["S3_ENDPOINT"] == "http://seaweedfs-s3:8333" and "AI_LLM_PROVIDER" not in plain


def test_a_port_moved_in_flipt_moves_the_forwards_the_smoke_urls_and_the_overview_page(tmp_path, monkeypatch, flipt):
    flipt["host-ports", "PORT_TRINO"] = "19000"
    flipt["host-ports", "PORT_PORTAL"] = "19001"
    flipt["host-ports", "PORT_SUPERSET"] = "19002"
    full = tmp_path / "full.env"
    assert gen_env.main(["--env", str(full)]) == 0
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(full))
    cluster = k8s.Cluster()
    tables = cluster.ports()
    hosts = {hp for _, _, hp, _ in k8s.forward_plan(tables, ["core"])}
    assert {19000, 19001} <= hosts and 8090 not in hosts
    assert k8s.Smoke(cluster, ["core"]).url("trino") == "http://localhost:19000"
    assert 19002 in {s["port"] for s in catalogue(ROOT, tables)["services"]}
    proxy = render(full, monkeypatch)["ConfigMap", "lakehouse-core", "portal"]
    assert "19001" in proxy["nginx.conf"]  # the page is served for the port the browser uses
