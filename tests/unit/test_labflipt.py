"""scripts/labflipt.py: what Flipt holds, how it is checked, and that nothing stands in for it."""

import contextlib
from pathlib import Path
from types import SimpleNamespace

import pytest

import featureflags
from scripts import config_page
from scripts.kube.config import labconfig, labflipt

ROOT = Path(__file__).resolve().parents[2]


REAL_FETCH, REAL_READ = labflipt.fetch, featureflags._read  # conftest replaces both


def load(tmp_path, text: str = ""):
    path = tmp_path / ".env"
    path.write_text(text)
    return labconfig.load(env_file=path)


def test_flipt_replaces_the_file_and_the_shell_and_env_file_never_replace_flipt(tmp_path, flipt, monkeypatch):
    flipt["storage", "S3_REGION"] = "from-flipt"
    flipt["host-ports", "PORT_TRINO"] = "9100"
    monkeypatch.setenv("S3_REGION", "shell")
    monkeypatch.setenv("PORT_TRINO", "9200")
    assert (load(tmp_path)["S3_REGION"], load(tmp_path)["PORT_TRINO"]) == ("from-flipt", "9100")
    with pytest.raises(labconfig.ConfigError, match="PORT_TRINO"):
        load(tmp_path, "PORT_TRINO=9200\n")


def test_a_setting_seeded_with_its_ports_filled_in_still_follows_the_port(tmp_path, flipt):
    flipt["storage", "S3_ENDPOINT"] = "http://seaweedfs-s3:8333"
    assert load(tmp_path)["S3_ENDPOINT"] == "http://seaweedfs-s3:8333"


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
    assert "group switcher top left" in str(e.value) and "docs/runbooks/k8s.md" in str(e.value)


def test_two_ports_of_flipt_on_one_number_are_refused(tmp_path, flipt):
    flipt["host-ports", "PORT_TRINO"] = labflipt.port_values(ROOT)["host"]["PORT_FLIPT"]
    with pytest.raises(ValueError, match="also the port of PORT_FLIPT"):
        load(tmp_path)


def run_as(found: str, rolled_out: int = 0):
    def run(argv, stdin=None, timeout=60):
        return (0, found, "") if "get" in argv else (rolled_out, "", "not ready")

    return run


def unreadable(*a, **k):
    raise labconfig.ConfigError("cannot read Flipt: gone")


def test_an_installed_flipt_that_cannot_be_read_is_an_error_and_a_missing_one_is_not():
    assert REAL_FETCH(ROOT, run=run_as("")).state == "absent"
    with pytest.raises(labconfig.ConfigError, match="cannot read Flipt: not ready.*Nothing was changed"):
        REAL_FETCH(ROOT, run=run_as("8080", rolled_out=1))


def test_a_cluster_that_does_not_answer_is_not_read_as_not_installed(tmp_path, monkeypatch):
    def down(argv, stdin=None, timeout=60):
        return 1, "", "connection refused"

    monkeypatch.setenv("MINIKUBE_HOME", str(tmp_path))
    assert REAL_FETCH(ROOT, run=down).state == "absent"  # no minikube profile: there is no lab
    profile = labflipt.encryption.minikube_home() / "profiles" / labflipt.CONTEXT
    profile.mkdir(parents=True)
    (profile / "config.json").write_text("{}")
    with pytest.raises(labconfig.ConfigError, match="is minikube stopped"):
        REAL_FETCH(ROOT, run=down)


def test_nothing_reads_the_files_instead_of_a_flipt_that_cannot_be_read(tmp_path, monkeypatch):
    monkeypatch.setattr(labflipt, "reading", unreadable)
    monkeypatch.setenv("FLIPT", "off")  # the old switch does nothing
    for read in (lambda: load(tmp_path), lambda: labflipt.budgets(ROOT)):
        with pytest.raises(labconfig.ConfigError, match="cannot read Flipt"):
            read()


@pytest.mark.parametrize("env", [{}, {"FLIPT_URL": "http://127.0.0.1:1"}])
def test_the_services_have_no_value_without_flipt_whatever_the_environment_says(env):
    env = env | {"AI_LLM_PROVIDER": "fake", "LANGSMITH_TRACING": "true", "RUNTIME__DLTHUB_TELEMETRY": "true"}
    for name in ("AI_LLM_PROVIDER", "LANGSMITH_TRACING", "RUNTIME__DLTHUB_TELEMETRY"):
        with pytest.raises(featureflags.FlagsUnavailable):
            REAL_READ(env, "ai", name, str)


def test_the_environment_does_not_override_what_flipt_answers(monkeypatch):
    monkeypatch.setattr(featureflags, "_read", lambda env, namespace, flag, kind: {str: "anthropic", bool: False}[kind])
    env = {"AI_LLM_PROVIDER": "fake", "LANGSMITH_TRACING": "true"}
    assert featureflags.provider(env) == "anthropic" and featureflags.tracing(env) is False


@pytest.mark.parametrize("name, least", [("profiles", None), ("k8s.requests", None)])
def test_core_cannot_be_given_less_than_the_file_so_that_flipt_can_start(flipt, name, least):
    group = {"profiles": "memory-limits", "k8s.requests": "memory-requests"}[name]
    flipt[group, "core"] = "0.1"
    with pytest.raises(labconfig.ConfigError, match="core runs Flipt"):
        labflipt.budgets(ROOT)


def test_make_config_writes_to_flipt_and_not_to_the_env_file(tmp_path, monkeypatch, flipt):
    env_file = tmp_path / ".env"
    env_file.write_text("FLIPT_API_TOKEN=t\n")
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
    cluster.update_realm()
    assert seen == [("grafana", 13030), ROOT]


def test_a_port_put_back_updates_the_sign_in_addresses_and_never_without_flipt(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import config_page  # the module `make up` imports
    import k8s

    realm = []
    monkeypatch.setattr(config_page.Apply, "apply_realm", lambda self: realm.append(self.ports.root))
    (tmp_path / ".env").write_text("")
    cluster = k8s.Cluster(root=ROOT)
    cluster.env_file = lambda: str(tmp_path / ".env")
    saved = []
    cluster.save_rollout = saved.append
    defaults = labflipt.port_values(ROOT)["host"]
    record = {"ports": defaults | {"PORT_FLIPT": "18999"}}
    values = cluster.values()
    cluster.apply_ports(["core", "governance"], values, record)
    assert realm == [ROOT] and saved == [{"ports": defaults}]
    cluster.apply_ports(["core", "governance"], values, record)
    assert len(realm) == 1
    monkeypatch.setattr(config_page.labflipt, "reading", unreadable)
    with pytest.raises(Exception, match="cannot read Flipt"):
        cluster.values()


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


def flipt_answering(held: dict, disabled=()):
    """A request function as Flipt 2.14 answers: the group's answer leaves a disabled variant flag out, the flag's own
    answer is a 404 only if Flipt does not have it."""

    def request(method, path, body=None, headers=None):
        group = headers["X-Flipt-Namespace"]
        name = path.removeprefix("/ofrep/v1/evaluate/flags").lstrip("/")
        if name:
            return (200 if (group, name) in held else 404), {}
        flags = [{"key": n, "value": v} for (g, n), v in held.items() if g == group and (g, n) not in disabled]
        return 200, {"flags": flags}

    return request


@pytest.mark.parametrize(
    ("group", "name", "value", "disabled"),
    [
        ("host-ports", "PORT_GRAFANA", "13030", True),
        ("ai", "AI_LLM_PROVIDER", "ollama", True),
        ("ai", "OLLAMA_URL", "http://x", True),
        ("memory-limits", "core", "9", True),
        ("ai", "AI_LLM_PROVIDER", "", False),  # no default variant
    ],
)
def test_a_flag_of_flipt_that_gives_no_value_is_refused_not_replaced_by_the_file(group, name, value, disabled):
    request = flipt_answering({(group, name): value}, disabled=[(group, name)] if disabled else [])
    with pytest.raises(labconfig.ConfigError, match=f"group {group}, flag {name}: it gives no value"):
        labflipt.evaluate(request, ROOT)


def test_a_flag_that_flipt_does_not_have_is_left_to_be_seeded():
    assert labflipt.evaluate(flipt_answering({("storage", "S3_REGION"): "r"}), ROOT) == {("storage", "S3_REGION"): "r"}


def test_writing_a_value_enables_the_flag():
    sent = []

    def request(method, path, body=None, headers=None):
        sent.append(body)
        return 200, {"resource": {"payload": {"enabled": False, "variants": []}}, "revision": "1"}

    labflipt.set_value(request, "host-ports", "PORT_GRAFANA", "13030")
    assert sent[-1]["payload"]["enabled"] is True


@pytest.mark.parametrize(("value", "reason"), [("fake", "DISABLED"), ("", "UNKNOWN")])
def test_the_services_refuse_a_flag_that_gives_no_value(monkeypatch, value, reason):
    details = SimpleNamespace(value=value, reason=reason, error_code=None, error_message=None)
    client = SimpleNamespace(get_string_details=lambda *a: details)
    monkeypatch.setattr(featureflags, "_client", lambda url, namespace: client)
    with pytest.raises(featureflags.FlagsUnavailable, match="disabled or has no default variant"):
        REAL_READ({"FLIPT_URL": "http://flipt"}, "ai", "AI_LLM_PROVIDER", str)


@pytest.mark.parametrize("kept", [True, False])
def test_up_after_down_does_not_refuse_on_file_values_that_the_kept_flipt_replaces(tmp_path, monkeypatch, kept):
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import k8s

    order = []
    monkeypatch.setattr(labflipt, "reading", lambda *a: labflipt.Reading("absent"))
    for name in ("guard", "check_chart_dependencies", "check_env_file", "start_minikube", "ensure_env_file"):
        monkeypatch.setattr(k8s.Cluster, name, lambda self, *a: None)
    monkeypatch.setattr(k8s.Cluster, "mem_total", lambda self: 1)  # the files' budgets do not fit
    monkeypatch.setattr(k8s.Cluster, "check_moved_ports", lambda self, record: order.append("ports"))
    cluster = k8s.Cluster(runner=lambda argv, *a: (0, "pvc/flipt" if kept and "pvc" in argv else "", ""), root=ROOT)
    cluster.env_file = lambda: str(tmp_path / ".env")
    (tmp_path / ".env").write_text("")

    def stop(*objects):
        order.append("apply")
        raise RuntimeError("enough")

    cluster.apply = stop
    with pytest.raises(RuntimeError if kept else k8s.Refused):
        cluster.up(["core"])
    assert order == (["apply"] if kept else [])  # without a kept Flipt the files are in force, and refused


def test_the_runbook_says_to_apply_the_realm_after_dropping_a_port_of_an_older_env_file():
    text = (ROOT / "docs/runbooks/k8s.md").read_text()
    paragraph = next(p for p in text.split("\n\n") if p.startswith("If an older `.env` moved"))
    assert "governance/apply_realm.py" in paragraph
