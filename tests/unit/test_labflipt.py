"""scripts/labflipt.py: what Flipt holds, how it is checked, and where it sits between the files and `.env`."""

import contextlib
from pathlib import Path

import pytest

import featureflags
from scripts import config_page
from scripts.kube.config import labconfig, labflipt

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def flipt(monkeypatch):
    """(group, flag) -> value, served as what Flipt holds."""
    values: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(labflipt, "reading", lambda root=ROOT: labflipt.Reading("ok", values))
    return values


def load(tmp_path, text: str = "", **environ):
    path = tmp_path / ".env"
    path.write_text(text)
    return labconfig.load(env_file=path, environ=environ)


def test_flipt_replaces_the_file_and_env_and_shell_replace_flipt(tmp_path, flipt):
    flipt["storage", "S3_REGION"] = "from-flipt"
    flipt["host-ports", "PORT_TRINO"] = "9100"
    assert (load(tmp_path)["S3_REGION"], load(tmp_path)["PORT_TRINO"]) == ("from-flipt", "9100")
    assert load(tmp_path, "PORT_TRINO=9200\n")["PORT_TRINO"] == "9200"
    assert load(tmp_path, S3_REGION="shell")["S3_REGION"] == "shell"


def test_a_setting_seeded_with_its_ports_filled_in_still_follows_the_port(tmp_path, flipt):
    flipt["storage", "S3_ENDPOINT"] = "http://seaweedfs-s3:8333"
    assert load(tmp_path, "CPORT_SEAWEEDFS_S3=9999\n")["S3_ENDPOINT"] == "http://seaweedfs-s3:9999"


def test_a_budget_of_flipt_replaces_the_file(flipt):
    flipt["memory-limits", "core"] = "8.5"
    flipt["combinations", "m4-full"] = "core, etl"
    budgets = labflipt.budgets(ROOT)
    assert budgets["profiles"]["core"] == 8.5
    assert ["core", "etl"] in [c["profiles"] for c in budgets["combination"]]


@pytest.mark.parametrize(
    ("group", "name", "value"),
    [
        ("host-ports", "PORT_TRINO", "80"),
        ("host-ports", "PORT_TRINO", "5000"),
        ("host-ports", "PORT_TRINO", "70000"),
        ("host-ports", "PORT_TRINO", "abc"),
        ("container-ports", "CPORT_FLIPT", "9000"),
        ("ai", "LANGSMITH_TRACING", "yes"),
        ("storage", "S3_REGION", " "),
        ("storage", "S3_ENDPOINT", "http://x:${CPORT_NONE}"),
        ("memory-limits", "core", "-1"),
        ("memory-limits", "core", "much"),
        ("vm-sizing", "vm_gib", "nan"),
        ("memory-requests", "core", "999"),
        ("combinations", "m4-full", "core,nothing"),
    ],
)
def test_a_bad_value_is_refused_naming_the_flag_and_where_to_fix_it(tmp_path, flipt, group, name, value):
    flipt[group, name] = value
    with pytest.raises(ValueError, match=f"group {group}, flag {name}") as e:
        load(tmp_path)
        labflipt.budgets(ROOT)
    assert "group switcher top left" in str(e.value) and "FLIPT=off" in str(e.value)


def test_two_ports_of_flipt_on_one_number_are_refused(tmp_path, flipt):
    flipt["host-ports", "PORT_TRINO"] = labflipt.port_values(ROOT)["host"]["PORT_FLIPT"]
    with pytest.raises(ValueError, match="also the port of PORT_FLIPT"):
        load(tmp_path)


def run_as(found: str, rolled_out: int = 0):
    def run(argv, stdin=None, timeout=60):
        return (0, found, "") if "get" in argv else (rolled_out, "", "not ready")

    return run


def test_without_flipt_the_files_are_used_and_an_unreachable_one_is_said_loudly(monkeypatch, capsys):
    assert labflipt.fetch(ROOT, run=run_as("")).state == "absent"
    assert capsys.readouterr().err == ""
    assert labflipt.fetch(ROOT, run=run_as("8080", rolled_out=1)).state == "unreachable"
    assert "WARNING: Flipt is installed but cannot be reached" in capsys.readouterr().err


def test_flipt_off_asks_nothing(monkeypatch):
    monkeypatch.setattr(labflipt, "fetch", lambda *a: pytest.fail("asked Flipt"))
    assert labflipt.reading(ROOT).state == "off"


def test_the_services_fall_back_to_the_safe_values_when_flipt_does_not_answer():
    env = {"FLIPT_URL": "http://127.0.0.1:1"}
    assert featureflags.provider(env) == "ollama"
    assert featureflags.tracing(env) is False and featureflags.dlt_telemetry(env) is False


def test_an_explicit_value_wins_over_flipt():
    env = {"FLIPT_URL": "http://127.0.0.1:1", "AI_LLM_PROVIDER": "FAKE", "LANGSMITH_TRACING": "true"}
    assert featureflags.provider(env) == "fake" and featureflags.tracing(env) is True


def test_make_config_writes_to_an_installed_flipt_and_drops_the_env_line(tmp_path, monkeypatch, flipt):
    env_file = tmp_path / ".env"
    env_file.write_text("FLIPT_API_TOKEN=t\nPORT_TRINO=9000\n")
    written = []
    monkeypatch.setattr(labflipt, "set_value", lambda request, *args: written.append(args))
    ports = config_page.Ports(env_file=env_file, environ={})
    ports.held = lambda name, port: None
    ports.connect = lambda port: contextlib.nullcontext("http://127.0.0.1:1")
    assert ports.save({"trino": 9100}) == ["PORT_TRINO"]
    assert written == [("host-ports", "PORT_TRINO", "9100")]
    assert env_file.read_text() == "FLIPT_API_TOKEN=t\n"


def test_up_checks_a_moved_port_and_updates_the_sign_in_addresses(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import config_page  # the module `make up` imports
    import k8s

    seen = []
    monkeypatch.setattr(config_page.labflipt, "reading", lambda root: config_page.labflipt.Reading("ok"))
    monkeypatch.setattr(config_page.labflipt, "stack_values", lambda root, found: {"PORT_GRAFANA": "13030"})
    monkeypatch.setattr(config_page.Ports, "held", lambda self, name, port: seen.append((name, port)))
    monkeypatch.setattr(config_page.Apply, "apply_realm", lambda self: seen.append(self.ports.root))
    cluster = k8s.Cluster(root=ROOT)
    (tmp_path / ".env").write_text("")
    cluster.env_file = lambda: str(tmp_path / ".env")
    cluster.check_moved_ports({})
    cluster.update_realm({})
    assert seen == [("grafana", 13030), ROOT]


@pytest.mark.parametrize("state", ["off", "unreachable"])
def test_ports_back_at_the_files_values_update_the_realm_without_flipt(tmp_path, monkeypatch, state):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import config_page  # the module `make up` imports
    import k8s

    monkeypatch.setattr(config_page.labflipt, "reading", lambda root=ROOT: config_page.labflipt.Reading(state))
    realm = []
    monkeypatch.setattr(config_page.Apply, "apply_realm", lambda self: realm.append(self.ports.environ))
    (tmp_path / ".env").write_text("")
    cluster = k8s.Cluster(root=ROOT)
    cluster.env_file = lambda: str(tmp_path / ".env")
    saved = []
    cluster.save_rollout = saved.append
    defaults = labflipt.port_values(ROOT)["host"]
    record = {"ports": defaults | {"PORT_FLIPT": "18999"}}
    cluster.apply_ports(["core", "governance"], cluster.values(), record)
    assert [(e["PORT_FLIPT"], e["FLIPT"]) for e in realm] == [(defaults["PORT_FLIPT"], "off")]
    assert saved == [{"ports": defaults}]
    cluster.apply_ports(["core", "governance"], cluster.values(), record)
    assert len(realm) == 1


def test_a_port_put_back_to_its_default_is_checked(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import config_page
    import k8s

    seen = []
    monkeypatch.setattr(config_page.Ports, "held", lambda self, name, port: seen.append(name))
    (tmp_path / ".env").write_text("")
    cluster = k8s.Cluster(root=ROOT)
    cluster.env_file = lambda: str(tmp_path / ".env")
    cluster.check_moved_ports({"ports": labflipt.port_values(ROOT)["host"] | {"PORT_GRAFANA": "13030"}})
    assert seen == ["grafana"]


def test_a_failed_question_to_a_running_cluster_is_not_read_as_not_installed(capsys):
    def run(argv, stdin=None, timeout=60):
        return (0, "", "") if "--raw" in argv else (1, "", "boom")

    assert labflipt.fetch(ROOT, run=run).state == "unreachable"
    assert "boom" in capsys.readouterr().err
    assert labflipt.fetch(ROOT, run=lambda *a: (1, "", "no cluster")).state == "absent"
