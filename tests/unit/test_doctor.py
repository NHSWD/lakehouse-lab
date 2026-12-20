import errno
import json
import re
import socket
import subprocess
import tomllib
from pathlib import Path

import pytest

from scripts import doctor as d

GIB = 2**30
ARM = d.PlatformInfo("Darwin", "arm64", False, True, 32 * GIB)


def info_ok(mem=26 * GIB, arch="aarch64", **extra):
    data = {
        "MemTotal": mem,
        "Architecture": arch,
        "ServerVersion": "29.10.1",
        "ClientInfo": {"Context": "desktop-linux"},
        **extra,
    }
    return d.DockerInfo(True, data=data)


def runner_for(rc=0, out="", err="", exc=None):
    def run(argv, timeout):
        if exc:
            raise exc
        return rc, out, err

    return run


def which_ok(_):
    return "/usr/bin/docker"


# ---- docker info classification


def test_cli_missing_via_which():
    i = d.read_docker_info(runner_for(), which=lambda _: None)
    assert i.kind == "cli-missing"
    assert d.check_docker_cli(i).status == d.FAIL
    assert d.check_docker_daemon(i).status == d.FAIL


def test_cli_missing_via_filenotfound():
    assert d.read_docker_info(runner_for(exc=FileNotFoundError()), which_ok).kind == "cli-missing"


def test_daemon_unreachable():
    err = "failed to connect to the docker API at unix:///x.sock: no such file or directory"
    i = d.read_docker_info(runner_for(1, '{"MemTotal":0}', err), which_ok)
    assert i.kind == "unreachable" and "no such file" in i.detail
    assert d.check_docker_daemon(i).status == d.FAIL
    assert d.check_docker_cli(i).status == d.PASS


def test_permission_denied_distinct():
    err = "permission denied while trying to connect to the docker API at unix:///x.sock"
    i = d.read_docker_info(runner_for(1, "", err), which_ok)
    assert i.kind == "permission-denied"
    assert "permission denied" in d.check_docker_daemon(i).message


def test_timeout():
    i = d.read_docker_info(runner_for(exc=subprocess.TimeoutExpired("docker", 15)), which_ok)
    assert i.kind == "timeout" and d.check_docker_daemon(i).status == d.FAIL


def test_bad_output():
    assert d.read_docker_info(runner_for(0, "not json"), which_ok).kind == "bad-output"
    assert d.read_docker_info(runner_for(0, "[1]"), which_ok).kind == "bad-output"


def test_server_errors_mean_unreachable():
    i = d.read_docker_info(runner_for(0, json.dumps({"ServerErrors": ["boom"], "MemTotal": 0})), which_ok)
    assert i.kind == "unreachable" and "boom" in i.detail


def test_daemon_ok():
    i = d.read_docker_info(runner_for(0, json.dumps(info_ok().data)), which_ok)
    r = d.check_docker_daemon(i)
    assert i.ok and r.status == d.PASS and "29.10.1" in r.message and "desktop-linux" in r.message


def test_failed_info_never_read_as_memtotal_zero():
    failed = d.read_docker_info(runner_for(1, '{"MemTotal":0,"Architecture":""}', "cannot connect"), which_ok)
    r = d.check_ram(ARM, failed)
    assert r.status == d.FAIL and "unavailable" in r.message
    assert "0.0" not in r.message


# ---- compose


@pytest.mark.parametrize(
    ("rc", "out", "status"),
    [
        (0, "v5.8.1\n", d.PASS),
        (0, "2.0.0", d.PASS),
        (0, "1.29.2", d.FAIL),
        (1, "", d.FAIL),
        (0, "", d.FAIL),
        (0, "dev", d.WARN),
    ],
)
def test_compose(rc, out, status):
    assert d.check_compose(runner_for(rc, out, "unknown command"), info_ok()).status == status


def test_compose_runner_errors_and_no_docker():
    assert d.check_compose(runner_for(exc=FileNotFoundError()), info_ok()).status == d.FAIL
    assert d.check_compose(runner_for(), d.DockerInfo(False, "unreachable")).status == d.FAIL


# ---- RAM thresholds (boundaries)


@pytest.mark.parametrize(
    ("gib", "status"),
    [
        (11.99, d.FAIL),
        (12, d.WARN),
        (24.99, d.WARN),
        (25, d.PASS),
        (25.4, d.PASS),
        (27, d.PASS),
        (27.01, d.WARN),
        (64, d.WARN),
    ],
)
def test_ram_boundaries(gib, status):
    assert d.check_ram(ARM, info_ok(mem=int(gib * GIB))).status == status


def test_ram_warn_message_matches_adr_0002():
    r = d.check_ram(ARM, info_ok(mem=16 * GIB))
    assert r.status == d.WARN
    assert "the full M4 profile set needs 26 GB" in r.message


def test_ram_thresholds_are_constants():
    assert (d.RAM_FAIL_BELOW_GIB, d.RAM_PASS_MIN_GIB, d.RAM_PASS_MAX_GIB) == (12, 25, 27)


@pytest.mark.parametrize("bad", [0, -1, None, "24", True])
def test_ram_invalid_memtotal_fails(bad):
    assert d.check_ram(ARM, info_ok(mem=bad)).status == d.FAIL


def test_host_ram_warns_when_small():
    small = d.PlatformInfo("Darwin", "arm64", False, True, 16 * GIB)
    assert d.check_ram(small, info_ok()).status == d.WARN
    assert d.check_ram(d.PlatformInfo("Darwin", "arm64", False, True, 31 * GIB), info_ok()).status == d.PASS
    assert d.check_ram(d.PlatformInfo("Darwin", "arm64", False, True, None), info_ok()).status == d.PASS


# ---- arch


@pytest.mark.parametrize(
    ("raw", "norm"), [("aarch64", "arm64"), ("arm64", "arm64"), ("AMD64", "x86_64"), ("x86_64", "x86_64"), ("", "")]
)
def test_normalize_arch(raw, norm):
    assert d.normalize_arch(raw) == norm


def test_arch_pass_aarch64_daemon():
    assert d.check_arch(ARM, info_ok(arch="aarch64")).status == d.PASS


def test_arch_x86_daemon_on_arm_host_fails():
    r = d.check_arch(ARM, info_ok(arch="x86_64"))
    assert r.status == d.FAIL and "x86_64" in r.message


def test_arch_translated_python_fails():
    assert d.check_arch(d.PlatformInfo("Darwin", "x86_64", True, True), info_ok()).status == d.FAIL
    assert d.check_arch(d.PlatformInfo("Darwin", "x86_64", False, True), info_ok()).status == d.FAIL


def test_arch_unknown_daemon_on_arm_fails():
    assert d.check_arch(ARM, d.DockerInfo(False, "unreachable")).status == d.FAIL


def test_arch_non_arm_host_only_warns():
    assert d.check_arch(d.PlatformInfo("Linux", "x86_64"), info_ok(arch="x86_64")).status == d.WARN
    assert d.check_arch(d.PlatformInfo("Linux", "x86_64"), d.DockerInfo(False, "cli-missing")).status == d.WARN


def test_arch_hw_unknown_falls_back_to_machine():
    assert d.check_arch(d.PlatformInfo("Linux", "aarch64"), info_ok()).status == d.PASS


def test_gather_platform_darwin(monkeypatch):
    monkeypatch.setattr(d.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(d.platform, "machine", lambda: "arm64")
    answers = {"sysctl.proc_translated": "0\n", "hw.optional.arm64": "1\n", "hw.memsize": "34359738368\n"}
    p = d.gather_platform(lambda argv, t: (0, answers[argv[-1]], ""))
    assert p == d.PlatformInfo("Darwin", "arm64", False, True, 34359738368)


def test_gather_platform_translated_and_missing_keys(monkeypatch):
    monkeypatch.setattr(d.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(d.platform, "machine", lambda: "x86_64")

    def run(argv, t):
        return (0, "1\n", "") if argv[-1] != "hw.memsize" else (1, "", "unknown oid")

    p = d.gather_platform(run)
    assert p.translated and p.hw_arm64 is True and p.mem_bytes is None


def test_gather_platform_non_darwin(monkeypatch):
    monkeypatch.setattr(d.platform, "system", lambda: "Linux")
    monkeypatch.setattr(d.platform, "machine", lambda: "x86_64")
    assert d.gather_platform(runner_for(exc=AssertionError)) == d.PlatformInfo("Linux", "x86_64")


# ---- ports


class FakeSocket:
    def __init__(self, log, busy, fam):
        self.log, self.busy, self.fam = log, busy, fam

    def bind(self, addr):
        self.log.append((self.fam, addr))
        err = self.busy.get((self.fam, addr[1]))
        if err:
            raise OSError(err, "boom")

    def close(self):
        self.log.append(("closed", self.fam))

    def setsockopt(self, *a):  # must never be called
        raise AssertionError("SO_REUSEADDR (or any setsockopt) must not be used")


def factory(busy=None, log=None):
    log = log if log is not None else []
    return lambda fam, typ: FakeSocket(log, busy or {}, fam)


V4, V6 = socket.AF_INET, socket.AF_INET6
NO_RUN = runner_for(1, "", "")


def test_probe_binds_both_families_without_reuseaddr():
    log = []
    assert d.probe_port(9333, factory(log=log), True) == "free"
    assert (V4, ("0.0.0.0", 9333)) in log and (V6, ("::", 9333)) in log
    assert log.count(("closed", V4)) == 1 and log.count(("closed", V6)) == 1


def test_probe_busy_on_either_family():
    assert d.probe_port(1, factory({(V4, 1): errno.EADDRINUSE}), True) == "busy"
    assert d.probe_port(1, factory({(V6, 1): errno.EADDRINUSE}), True) == "busy"
    assert d.probe_port(1, factory({(V6, 1): errno.EADDRINUSE}), False) == "free"  # v6 disabled: not probed


def test_probe_ipv6_unsupported_is_skipped():
    for e in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
        assert d.probe_port(1, factory({(V6, 1): e}), True) == "free"


def test_probe_eacces_and_other_errors_unknown():
    assert d.probe_port(80, factory({(V4, 80): errno.EACCES}), True) == "unknown"
    assert d.probe_port(80, factory({(V4, 80): errno.EIO}), True) == "unknown"
    assert d.probe_port(80, factory({(V6, 80): errno.EAFNOSUPPORT}), True) == "free"
    assert d.probe_port(80, factory({(V4, 80): errno.EAFNOSUPPORT}), True) == "unknown"


PORTS = {"a": 1001, "b": 1002}


def test_check_ports_pass():
    r = d.check_ports(PORTS, "core", factory(), NO_RUN, True)
    assert r.status == d.PASS and "2 ports" in r.message


def test_check_ports_fail_names_owner():
    lsof = "COMMAND PID USER\ncom.docke 123 me\n"
    r = d.check_ports(PORTS, "core", factory({(V4, 1002): errno.EADDRINUSE}), runner_for(0, lsof), True)
    assert r.status == d.FAIL and "b:1002" in r.message and "com.docke (pid 123)" in r.message and r.fix


def test_check_ports_busy_without_lsof():
    r = d.check_ports(PORTS, "core", factory({(V4, 1001): errno.EADDRINUSE}), runner_for(exc=FileNotFoundError()), True)
    assert r.status == d.FAIL and "a:1001" in r.message


def test_check_ports_own_stack_is_pass():
    r = d.check_ports(PORTS, "core", factory({(V4, 1001): errno.EADDRINUSE}), NO_RUN, True, stack_up=True)
    assert r.status == d.PASS and "running" in r.message


def test_check_ports_unknown_warns():
    r = d.check_ports(PORTS, "core", factory({(V4, 1001): errno.EACCES}), NO_RUN, True)
    assert r.status == d.WARN


def test_stack_running():
    assert d.stack_running(runner_for(0, "abc\n"), info_ok())
    assert not d.stack_running(runner_for(0, "\n"), info_ok())
    assert not d.stack_running(runner_for(1, "abc"), info_ok())
    assert not d.stack_running(runner_for(exc=FileNotFoundError()), info_ok())
    assert not d.stack_running(runner_for(0, "abc"), d.DockerInfo(False, "unreachable"))


def test_stack_running_filters_on_the_compose_project_name():
    compose = (Path(__file__).resolve().parents[2] / "deploy" / "compose" / "docker-compose.yml").read_text()
    name = re.search(r"^name: (\S+)$", compose, re.M).group(1)
    seen = []

    def run(argv, t):
        seen.append(argv)
        return 0, "abc\n", ""

    assert d.stack_running(run, info_ok())
    assert f"label=com.docker.compose.project={name}" in seen[0]


def test_port_owner_edge_cases():
    assert d.port_owner(1, runner_for(0, "")) == ""
    assert d.port_owner(1, runner_for(exc=subprocess.TimeoutExpired("lsof", 5))) == ""


# ---- ports data file


def write_ports(tmp_path, text):
    p = tmp_path / "ports.toml"
    p.write_text(text)
    return p


def test_load_ports(tmp_path):
    p = write_ports(tmp_path, "[profiles.core]\nx = 1234\n[profiles.more]\ny = 99\n")
    assert d.load_ports(p, "core") == {"x": 1234}


@pytest.mark.parametrize(
    "text",
    [
        "[profiles.core]\nx = 0\n",
        "[profiles.core]\nx = 70000\n",
        '[profiles.core]\nx = "80"\n',
        "[profiles.core]\nx = true\n",
        "not = [toml",
    ],
)
def test_load_ports_invalid(tmp_path, text):
    with pytest.raises(d.UsageError):
        d.load_ports(write_ports(tmp_path, text), "core")


def test_load_ports_unknown_profile_and_missing_file(tmp_path):
    with pytest.raises(d.UsageError, match="unknown profile"):
        d.load_ports(write_ports(tmp_path, "[profiles.core]\nx = 1\n"), "nope")
    with pytest.raises(d.UsageError, match="cannot read"):
        d.load_ports(tmp_path / "missing.toml", "core")


def test_shipped_core_profile_is_valid_and_unique():
    ports = d.load_ports(d.DEFAULT_PORTS_FILE, "core")
    assert ports and len(set(ports.values())) == len(ports)
    assert not {5000, 7000} & set(ports.values())


def test_check_logic_has_no_hardcoded_core_ports():
    src = Path(d.__file__).read_text()
    for port in ("9333", "8181", "8090", "5432"):
        assert port not in src


# ---- output, exit codes, main


def R(status):
    return d.Result("x", status, "m", "fix it")


def test_exit_codes():
    assert d.exit_code([R(d.PASS), R(d.WARN)], False) == 0
    assert d.exit_code([R(d.PASS), R(d.FAIL)], False) == 1
    assert d.exit_code([R(d.PASS), R(d.WARN)], True) == 1
    assert d.exit_code([R(d.PASS)], True) == 0
    assert d.exit_code([R(d.WARN), R(d.FAIL)], True) == 1


def test_render_text_lines_and_hints():
    out = d.render_text([R(d.PASS), R(d.WARN), R(d.FAIL)], color=False)
    lines = out.splitlines()
    assert lines[0] == "[PASS] m" and lines[1] == "[WARN] m" and lines[2].strip() == "fix: fix it"
    assert lines[3] == "[FAIL] m" and lines[4].strip() == "fix: fix it"
    assert lines[-1] == "doctor: 1 passed, 1 warning, 1 failed"
    assert "fix" not in lines[0]
    assert "\033[" in d.render_text([R(d.FAIL)], color=True)
    assert "2 warnings" in d.render_text([R(d.WARN), R(d.WARN)], False)


def test_render_json():
    data = json.loads(d.render_json([R(d.PASS), R(d.FAIL)]))
    assert data["summary"] == {"pass": 1, "warn": 0, "fail": 1}
    assert data["checks"][0] == {"id": "x", "status": "PASS", "message": "m", "fix": "fix it"}


def test_run_checks_all_healthy():
    def run(argv, t):
        if argv[:2] == ["docker", "info"]:
            return 0, json.dumps(info_ok().data), ""
        if argv[:2] == ["docker", "compose"]:
            return 0, "5.8.1\n", ""
        if argv[0] == "kustomize":
            return 0, "v5.8.3\n", ""
        return 0, "", ""

    res = d.run_checks(run, factory(), ARM, PORTS, "core", which=which_ok, has_ipv6=True)
    assert [r.id for r in res] == ["docker_cli", "docker_daemon", "docker_compose", "kustomize", "arch", "ram", "ports"]
    assert all(r.status == d.PASS for r in res)


def test_run_checks_docker_down_gives_failures():
    res = d.run_checks(runner_for(1, "", "Cannot connect"), factory(), ARM, PORTS, "core", which=which_ok)
    status = {r.id: r.status for r in res}
    assert status["docker_daemon"] == d.FAIL and status["ram"] == d.FAIL and status["arch"] == d.FAIL


def test_main_usage_errors(tmp_path, capsys):
    with pytest.raises(SystemExit) as e:
        d.main(["--bogus"])
    assert e.value.code == 2
    assert d.main(["--profile", "nope"]) == 2
    assert d.main(["--ports-file", str(tmp_path / "missing.toml")]) == 2
    assert "doctor: error" in capsys.readouterr().err


def test_main_internal_error_is_2(monkeypatch, capsys):
    def boom(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(d, "gather_platform", boom)
    assert d.main([]) == 2
    assert "internal error" in capsys.readouterr().err


def test_main_json_and_strict(monkeypatch, capsys):
    monkeypatch.setattr(d, "gather_platform", lambda r: ARM)
    monkeypatch.setattr(d, "run_checks", lambda *a, **k: [R(d.WARN)])
    assert d.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["warn"] == 1
    assert d.main(["--strict"]) == 1
    assert "[WARN]" in capsys.readouterr().out


# ---- deploy/ports.toml (ADR-0002 section 5)

PORTS_FILE = Path(__file__).resolve().parents[2] / "deploy" / "ports.toml"
ALL_PROFILES = ["core", "etl", "governance", "bi", "ai", "obs"]
FORBIDDEN_PORTS = {5000, 7000, 80, 443}


def _ports_data():
    import tomllib

    with open(PORTS_FILE, "rb") as f:
        return tomllib.load(f)


def test_ports_file_has_every_adr_profile():
    assert sorted(_ports_data()["profiles"]) == sorted(ALL_PROFILES)


def test_no_duplicate_or_forbidden_ports_across_all_profiles():
    data = _ports_data()
    tables = list(data["profiles"].values()) + list(data.get("host_native", {}).values())
    ports = [p for t in tables for p in t.values()]
    assert len(ports) == len(set(ports)), "a host port is used twice"
    assert not FORBIDDEN_PORTS & set(ports)
    assert all(isinstance(p, int) and 1 <= p <= 65535 for p in ports)


@pytest.mark.parametrize("profile", ALL_PROFILES)
def test_load_ports_works_for_every_profile(profile):
    ports = d.load_ports(PORTS_FILE, profile)
    assert all(isinstance(p, int) for p in ports.values())


def test_host_native_ollama_is_not_probed_for_conflicts():
    assert 11434 in _ports_data()["host_native"]["ai"].values()
    # The ai profile probes only its own published ports (the chat UI), never host-native Ollama.
    assert 11434 not in d.load_ports(PORTS_FILE, "ai").values()
    assert list(d.load_ports(PORTS_FILE, "ai")) == ["chat"]


@pytest.mark.parametrize(
    "env_text,environ,expected",
    [
        (None, {}, 8080),
        (None, {"PORT_TRINO": "9001"}, 9001),
        ("PORT_TRINO=9000\n", {}, 9000),
        ("PORT_TRINO=9000\n", {"PORT_TRINO": "9001"}, 9001),
        ("PORT_TRINO=9000\n", {"PORT_TRINO": ""}, 9000),
        ("PORT_TRINO=nope\n", {"PORT_TRINO": "9001"}, 9001),
    ],
)
def test_apply_overrides_precedence(tmp_path, env_text, environ, expected):
    env = tmp_path / ".env"
    if env_text is not None:
        env.write_text(env_text)
    assert d.apply_overrides({"trino": 8080}, env, environ) == {"trino": expected}


@pytest.mark.parametrize("raw", ["abc", "0", "65536", "-1"])
def test_apply_overrides_invalid_shell_value(tmp_path, raw):
    with pytest.raises(d.UsageError, match="invalid PORT_TRINO in the shell environment"):
        d.apply_overrides({"trino": 8080}, tmp_path / ".env", {"PORT_TRINO": raw})


# ---- ollama (ai profile, ADR-0008)
def tags(*names):
    return json.dumps({"models": [{"name": n} for n in names]})


def test_ollama_passes_with_both_models_pulled():
    r = d.check_ollama(
        11434, ("qwen2.5:7b", "nomic-embed-text"), lambda url, t: tags("qwen2.5:7b", "nomic-embed-text:latest")
    )
    assert r.status == d.PASS


def test_ollama_fails_when_a_model_is_missing_and_names_the_pull():
    r = d.check_ollama(11434, ("qwen2.5:7b", "nomic-embed-text"), lambda url, t: tags("nomic-embed-text:latest"))
    assert r.status == d.FAIL and "ollama pull qwen2.5:7b" in r.fix


def test_ollama_fails_when_nothing_answers():
    def refuse(url, t):
        raise ConnectionRefusedError("refused")

    r = d.check_ollama(11434, ("qwen2.5:7b",), refuse)
    assert r.status == d.FAIL and "ollama serve" in r.fix


def test_ollama_fails_on_a_bad_body():
    assert d.check_ollama(11434, ("m",), lambda url, t: "<html>").status == d.FAIL


def test_ai_vm_ram_warns_above_24_gib_for_the_7b_only():
    assert d.check_ai_vm_ram(info_ok(mem=26 * GIB), "qwen2.5:7b").status == d.WARN
    assert d.check_ai_vm_ram(info_ok(mem=24 * GIB), "qwen2.5:7b").status == d.PASS
    assert d.check_ai_vm_ram(info_ok(mem=26 * GIB), "qwen2.5-coder:3b").status == d.PASS


def test_ollama_is_checked_only_when_asked(tmp_path):
    ports = tmp_path / "p.toml"
    ports.write_text("[host_native.ai]\nollama = 11434\n")
    assert d.ollama_port(ports, {}, {}) == 11434
    assert d.ollama_port(ports, {"PORT_OLLAMA": "21434"}, {}) == 21434
    with pytest.raises(d.UsageError):
        d.ollama_port(ports, {"PORT_OLLAMA": "x"}, {})
    assert d.ollama_models({}, {}) == d.DEFAULT_OLLAMA_MODELS
    assert d.ollama_models({"OLLAMA_CHAT_MODEL": "m"}, {})[0] == "m"


def test_langsmith_warns_only_when_flag_and_key_are_set():
    assert d.check_langsmith({}, {}).status == d.PASS
    assert d.check_langsmith({"LANGSMITH_TRACING": "true"}, {}).status == d.PASS
    assert d.check_langsmith({"LANGSMITH_API_KEY": "k"}, {}).status == d.PASS
    assert d.check_langsmith({"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "k"}, {}).status == d.WARN


def test_kustomize_missing_is_a_warning_not_a_failure():
    def run(argv, t):
        raise FileNotFoundError(argv[0])

    r = d.check_kustomize(run)
    assert r.status == d.WARN and "brew install kustomize" in r.fix


@pytest.mark.parametrize(("gib", "status"), [(20.9, d.WARN), (21, d.PASS), (22.5, d.PASS), (22.6, d.WARN)])
def test_ram_passes_the_kubernetes_vm_size(gib, status):
    r = d.check_ram(ARM, info_ok(mem=int(gib * GIB)))
    assert r.status == status
    assert ("Kubernetes size" in r.message) == (status == d.PASS)


def test_kubernetes_ram_band_matches_the_budget_file():
    with open(d.ROOT / "deploy" / "budgets.toml", "rb") as f:
        vm = tomllib.load(f)["k8s"]["vm_gib"]
    assert d.RAM_K8S_MIN_GIB == vm - 1 and d.RAM_K8S_MAX_GIB == vm + 0.5
