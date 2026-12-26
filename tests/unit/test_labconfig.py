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
    values = labconfig.load(env_file=tmp_path / "none", environ={})
    assert values["PORT_TRINO"] == "8090" and values["CPORT_TRINO"] == "8080"
    assert values["TRINO_PORT"] == "8080" and values["SPARK_REMOTE"] == "sc://spark:15002"
    assert values["TRINO_HTTP_PORT"] == "8080"
    assert not set(labflipt.LIVE) & set(values)  # the services read these from Flipt


def test_a_live_flag_in_the_env_file_is_refused_naming_the_line_and_the_group_switcher(tmp_path):
    path = env(tmp_path, "PORT_TRINO=9000\nLANGSMITH_TRACING=false\n")
    with pytest.raises(ValueError, match="remove LANGSMITH_TRACING from line 2 .it holds the default"):
        labconfig.load(env_file=path, environ={})
    assert labconfig.load(env_file=tmp_path / "none", environ={"AI_LLM_PROVIDER": "fake"})["AI_LLM_PROVIDER"] == "fake"


def test_env_file_replaces_defaults_and_the_shell_replaces_both(tmp_path):
    path = env(tmp_path, "PORT_TRINO=9000\nS3_REGION=a\nOLLAMA_CHAT_MODEL=b\nCPORT_TRINO=8081\nKEYCLOAK_REALM=\n")
    values = labconfig.load(env_file=path, environ={"S3_REGION": "c", "OLLAMA_CHAT_MODEL": "", "HOME": "/x"})
    assert (values["PORT_TRINO"], values["S3_REGION"], values["OLLAMA_CHAT_MODEL"]) == ("9000", "c", "b")
    assert values["TRINO_PORT"] == "8081"  # a setting follows the port it names
    assert values["KEYCLOAK_REALM"] == "lakehouse"  # empty is unset
    assert "HOME" not in values


def test_a_secret_or_api_key_exported_in_the_shell_is_not_taken(tmp_path):
    path = env(tmp_path, "POSTGRES_PASSWORD=file\n")
    values = labconfig.load(env_file=path, environ={"POSTGRES_PASSWORD": "shell", "ANTHROPIC_API_KEY": "shell"})
    assert values["POSTGRES_PASSWORD"] == "file" and "ANTHROPIC_API_KEY" not in values


def test_names_an_existing_env_file_holds_are_accepted(tmp_path):
    names = [*labconfig.read_secrets(ROOT), "PORT_SPARK_MASTER_UI", "PORT_OLLAMA", "LANGSMITH_ENDPOINT"]
    path = env(tmp_path, "".join(f"{n}=1\n" for n in names))
    assert labconfig.load(env_file=path, environ={})["ANTHROPIC_API_KEY"] == "1"


@pytest.mark.parametrize(
    ("line", "match"),
    [
        ("TRINO_HSOT=hidden-value", "unknown name.*TRINO_HSOT"),
        ("LANGSMITH_TRACING=hidden-value", "remove LANGSMITH_TRACING from line 1"),
        ("AI_LLM_PROVIDER=hidden-value", "remove AI_LLM_PROVIDER from line 1"),
        ("PORT_TRINO=hidden-value", "invalid PORT_TRINO"),
    ],
)
def test_a_wrong_line_is_refused_naming_the_file_and_no_value(tmp_path, line, match):
    path = env(tmp_path, line + "\n")
    with pytest.raises(ValueError, match=match) as e:
        labconfig.load(env_file=path, environ={})
    assert str(path) in str(e.value) and "hidden-value" not in str(e.value)


def test_a_wrong_flag_in_the_shell_names_the_shell(tmp_path):
    with pytest.raises(ValueError, match="shell environment"):
        labconfig.load(env_file=tmp_path / "none", environ={"LANGSMITH_TRACING": "yes"})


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
    with pytest.raises(ValueError, match="unknown name.*NEW_PASSWORD"):
        labconfig.load(env_file=env(tmp_path, "NEW_PASSWORD=x\n"), environ={})


def render(path: Path, monkeypatch) -> dict:
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(path))
    cert = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----\n"
    cluster = k8s.Cluster(runner=lambda argv, stdin, timeout: (0, cert, ""))
    return {
        (o["kind"], o["metadata"]["namespace"], o["metadata"]["name"]): o.get("data")
        for o in cluster.config_objects(list(k8s.SUPPORTED))
    }


def test_an_env_file_with_every_old_line_renders_what_a_secrets_only_one_does(tmp_path, monkeypatch):
    """The old `.env` repeated every port and setting; the objects of the cluster do not change without them."""
    slim = tmp_path / "slim.env"
    assert gen_env.main(["--env", str(slim)]) == 0
    old = {k: v for k, v in DEFAULTS.items() if k not in labflipt.LIVE}
    full = env(tmp_path, slim.read_text() + "".join(f"{k}={v}\n" for k, v in old.items()))
    objs = render(slim, monkeypatch)
    assert objs == render(full, monkeypatch)
    plain = objs["ConfigMap", "lakehouse-core", "lakehouse-env"]
    assert plain["S3_ENDPOINT"] == "http://seaweedfs-s3:8333" and "AI_LLM_PROVIDER" not in plain


def test_a_port_override_moves_the_forwards_the_smoke_urls_and_the_overview_page(tmp_path, monkeypatch):
    path = env(tmp_path, "PORT_TRINO=19000\nPORT_PORTAL=19001\nPORT_SUPERSET=19002\n")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(path))
    cluster = k8s.Cluster()
    tables = cluster.ports()
    hosts = {hp for _, _, hp, _ in k8s.forward_plan(tables, ["core"])}
    assert {19000, 19001} <= hosts and 8090 not in hosts
    assert k8s.Smoke(cluster, ["core"]).url("trino") == "http://localhost:19000"
    assert 19002 in {s["port"] for s in catalogue(ROOT, tables)["services"]}
    full = tmp_path / "full.env"
    assert gen_env.main(["--env", str(full)]) == 0
    full.write_text(full.read_text() + path.read_text())
    proxy = render(full, monkeypatch)["ConfigMap", "lakehouse-core", "portal"]
    assert "19001" in proxy["nginx.conf"]  # the page is served for the port the browser uses
