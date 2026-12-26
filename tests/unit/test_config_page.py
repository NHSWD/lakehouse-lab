import contextlib
import errno
import http.client
import json
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest import mock

import pytest

from scripts import config_page as cp

ROOT = Path(__file__).resolve().parents[2]
SECRET = "s3cr3t-value-never-served"
ENV = f"# mine\nKEYCLOAK_ADMIN_PASSWORD={SECRET}\nFLIPT_API_TOKEN=token\n"


def sockets(busy):
    class Fake:
        def __init__(self, *_):
            pass

        def bind(self, address):
            if address[1] in busy:
                raise OSError(errno.EADDRINUSE, "in use")

        def close(self):
            pass

    return Fake


def runner(listeners):
    """lsof and ps for `listeners`: port -> command line of the process that holds it."""

    def run(argv, timeout):
        if argv[0] == "lsof":
            port = int(argv[2].removeprefix("-iTCP:"))
            if port not in listeners:
                return 1, "", ""
            if argv[-1] == "-t":
                return 0, f"{port}\n", ""
            return 0, f"COMMAND PID\n{listeners[port].split()[0]} {port} x\n", ""
        return 0, listeners[int(argv[-1])], ""

    return run


def forward_of(namespace, svc, host, container):
    return f"kubectl --context minikube -n {namespace} port-forward --address 127.0.0.1 svc/{svc} {host}:{container}"


@pytest.fixture
def env_file(tmp_path, flipt, monkeypatch):
    """A secrets-only env file, next to a Flipt that moved Superset and takes what is saved."""
    flipt["host-ports", "PORT_SUPERSET"] = "8089"
    monkeypatch.setattr(
        cp.labflipt, "set_value", lambda request, group, name, value: flipt.__setitem__((group, name), value)
    )
    path = tmp_path / ".env"
    path.write_text(ENV)
    path.chmod(0o600)
    return path


def ports(env_file, busy=(), listeners=None, environ=None):
    out = cp.Ports(
        ROOT,
        env_file,
        environ or {},
        sockets(set(busy)),
        runner({} if listeners is None else listeners),
        has_ipv6=False,
    )
    out.connect = lambda port: contextlib.nullcontext("http://127.0.0.1:1")
    return out


def row(p, name):
    return next(r for r in p.rows() if r["name"] == name)


def test_every_host_port_is_listed_with_default_and_override(env_file):
    p = ports(env_file)
    tables, native = cp.port_tables(ROOT)
    assert {r["name"] for r in p.rows()} == {n for t in tables.values() for n in t} | set(native)
    superset = row(p, "superset")
    assert (superset["profile"], superset["default"], superset["override"], superset["port"]) == (
        "bi",
        8088,
        8089,
        8089,
    )
    assert row(p, "grafana")["override"] is None
    assert row(p, "ollama")["editable"] is False
    assert SECRET not in json.dumps(p.rows())


@pytest.mark.parametrize(
    "changes, reason",
    [
        ({"grafana": 70000}, "out of range"),
        ({"grafana": 1023}, "out of range"),
        ({"grafana": 443}, "reserved"),
        ({"grafana": 5000}, "reserved"),
        ({"grafana": 7000}, "reserved"),
        ({"grafana": 80}, "reserved"),
        ({"grafana": 9090}, "duplicate: port 9090 is also the port of prometheus"),
        ({"grafana": 11434}, "duplicate"),
        ({"grafana": 3100, "prometheus": 3100}, "duplicate"),
        ({"grafana": "3100"}, "not a whole number"),
        ({"grafana": True}, "not a whole number"),
        ({"ollama": 3100}, "unknown port name"),
        ({"KEYCLOAK_ADMIN_PASSWORD": 3100}, "unknown port name"),
        ({"grafana": 3100}, "already in use"),
    ],
)
def test_a_refused_change_says_why_and_writes_nothing(env_file, changes, reason):
    with pytest.raises(cp.Invalid, match=reason):
        ports(env_file, busy=[3100], listeners={3100: "python3 -m http.server"}).save(changes)
    assert env_file.read_text() == ENV


def test_a_port_held_by_the_labs_forward_does_not_block_keeping_it(env_file, flipt):
    """Grafana was moved, make forward still holds the old port: going back to it is fine."""
    flipt["host-ports", "PORT_GRAFANA"] = "3100"
    held = {3030: forward_of("lakehouse-obs", "grafana", 3030, 3000)}
    assert ports(env_file, busy=[3030], listeners=held).save({"grafana": None}) == ["PORT_GRAFANA"]
    assert flipt["host-ports", "PORT_GRAFANA"] == "3030"


@pytest.mark.parametrize(
    "command",
    [
        forward_of("lakehouse-obs", "prometheus", 3100, 9090),  # the lab's forward of another service
        forward_of("other", "grafana", 3100, 3000),
        "kubectl --context prod -n lakehouse-obs port-forward svc/grafana 3100:3000",
        "python3 server.py port-forward svc/grafana 3100:3000",
    ],
)
def test_any_other_holder_blocks_the_port(env_file, command):
    with pytest.raises(cp.Invalid, match="in use"):
        ports(env_file, busy=[3100], listeners={3100: command}).save({"grafana": 3100})


def test_save_writes_only_changed_ports_to_flipt_and_never_the_env_file(env_file, flipt):
    p = ports(env_file)
    assert p.save({"grafana": 3100, "superset": 8089, "trino": 8090}) == ["PORT_GRAFANA"]
    assert flipt["host-ports", "PORT_GRAFANA"] == "3100"
    assert p.save({"superset": None, "grafana": 3030}) == ["PORT_GRAFANA", "PORT_SUPERSET"]  # 3030: the default
    assert (flipt["host-ports", "PORT_GRAFANA"], flipt["host-ports", "PORT_SUPERSET"]) == ("3030", "8088")
    assert env_file.read_text() == ENV


def test_without_a_flipt_nothing_is_saved(env_file, monkeypatch):
    monkeypatch.setattr(cp.labflipt, "reading", lambda *a: cp.labflipt.Reading("absent"))
    with pytest.raises(cp.Invalid, match="run make up first"):
        ports(env_file).save({"grafana": 3100})
    assert env_file.read_text() == ENV


def test_no_env_file_is_never_created(tmp_path):
    with pytest.raises(cp.Invalid, match="no env file"):
        ports(tmp_path / ".env").save({"grafana": 3100})
    assert not (tmp_path / ".env").exists()


# ---------------------------------------------------------------- apply


class Forward:
    stopped = False

    def poll(self):
        return None

    def kill(self):
        self.stopped = True

    def wait(self):
        pass


def apply_of(env_file, fail=None, profiles=("core", "governance", "obs"), holder=None):
    """An Apply with everything outside faked, and the list of what it ran."""
    ran, listeners, forwards = [], {}, []

    def run(argv, env):
        assert env["LAKEHOUSE_ENV_FILE"] == str(env_file) and "MAKEFLAGS" not in env
        step = argv[4] if argv[0] == "make" else "realm"
        ran.append(step if step != "up" else f"up {argv[5]}")
        return 1 if step == fail else 0

    def spawn(namespace, svc, port, cport):
        ran.append(f"forward {svc} {port}")
        listeners[port] = holder or forward_of(namespace, svc, port, cport)
        forwards.append(Forward())
        return forwards[-1]

    p = ports(env_file, listeners=listeners, environ={"MAKEFLAGS": "w"})
    cluster = mock.Mock(ports=lambda: cp.labconfig.port_tables(ROOT, cp.labconfig.load(ROOT, env_file)))
    apply = cp.Apply(
        p,
        cluster,
        run=run,
        profiles=lambda _: list(profiles),
        spawn=spawn,
        listening=lambda port: port in listeners,
        answers=lambda port: True,
        sleep=lambda _: None,
    )
    return apply, ran, forwards


def finish(apply):
    assert apply.start()
    apply.thread.join()
    return apply.status


def test_apply_locks_runs_up_then_the_realm_on_the_new_keycloak_port_and_unlocks(env_file, flipt):
    flipt["host-ports", "PORT_KEYCLOAK"] = "8190"
    apply, ran, forwards = apply_of(env_file)
    status = finish(apply)
    assert ran == ["stack-lock", "up PROFILES=core,governance,obs", "forward keycloak 8190", "realm", "stack-unlock"]
    assert status["ok"] and "restart make forward" in status["message"].lower()
    assert forwards[0].stopped


@pytest.mark.parametrize("fail", ["up", "realm"])
def test_apply_releases_the_lock_after_a_failure(env_file, fail):
    apply, ran, forwards = apply_of(env_file, fail=fail)
    assert finish(apply)["ok"] is False
    assert ran[-1] == "stack-unlock"
    assert ("realm" in ran) == (fail == "realm")
    assert all(f.stopped for f in forwards)


def test_a_held_lock_runs_nothing(env_file):
    apply, ran, _ = apply_of(env_file, fail="stack-lock")
    status = finish(apply)
    assert ran == ["stack-lock"] and "lock is held" in status["message"] and status["ok"] is False


def test_nothing_installed_runs_no_up(env_file):
    apply, ran, _ = apply_of(env_file, profiles=())
    assert finish(apply)["ok"] is False
    assert ran == ["stack-lock", "stack-unlock"]


def test_the_admin_password_is_not_sent_to_another_program_on_keycloaks_port(env_file):
    apply, ran, _ = apply_of(env_file, holder="python3 evil.py")
    assert "another program" in finish(apply)["message"]
    assert "realm" not in ran and ran[-1] == "stack-unlock"


def test_one_look_without_an_owner_does_not_stop_the_realm(env_file):
    """make forward restarts its forwards while pods are replaced."""
    apply, ran, _ = apply_of(env_file)
    looks = []

    def run(argv, timeout):
        looks.append(argv)
        return (1, "", "") if len(looks) == 1 else inner(argv, timeout)

    inner = apply.ports.runner
    apply.ports.runner = run
    apply.listening = lambda port: True
    namespace, svc, port, cport = next(
        f for f in cp.forward_plan(apply.cluster.ports(), ["governance"]) if f[1] == "keycloak"
    )
    inner = runner({port: forward_of(namespace, svc, port, cport)})
    apply.apply_realm()
    assert ran == ["realm"]


def test_two_applies_cannot_run_at_once(env_file):
    apply, _, _ = apply_of(env_file)
    release = threading.Event()
    apply.apply = lambda: release.wait(5) and "done"
    assert apply.start()
    assert not apply.start()
    release.set()
    apply.thread.join()
    assert apply.start()
    apply.thread.join()


# `main()` with an Apply that only waits, then leaves a mark where the real one releases the stack lock
SIGNALLED = """
import sys, time
from pathlib import Path
from scripts import config_page as cp

def apply(self):
    try:
        Path(sys.argv[1], "started").touch()
        time.sleep(2)
    finally:
        Path(sys.argv[1], "released").touch()
    return "done"

cp.Apply.apply = apply
sys.exit(cp.main())
"""


@pytest.mark.parametrize(
    "first, second",
    [
        (signal.SIGHUP, signal.SIGHUP),
        (signal.SIGTERM, signal.SIGTERM),
        (signal.SIGINT, signal.SIGTERM),
        (signal.SIGINT, signal.SIGINT),
    ],
)
def test_signals_during_an_apply_do_not_stop_the_release_of_the_lock(tmp_path, first, second):
    process = subprocess.Popen(
        [sys.executable, "-u", "-c", SIGNALLED, str(tmp_path)],
        cwd=ROOT,
        env={"LAKEHOUSE_ENV_FILE": str(tmp_path / ".env"), "PATH": "/usr/bin:/bin"},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        process.stdout.readline()  # "ports of ..."
        url = process.stdout.readline().split()[1]
        address, token = url.removeprefix("http://").split("/#")
        c = http.client.HTTPConnection(address, timeout=10)
        headers = {"Origin": f"http://{address}", "X-Token": token}
        c.request("POST", "/api/apply", "{}", headers)  # from a request thread, as on the page
        assert c.getresponse().status == 202
        c.close()
        end = time.monotonic() + 10
        while not (tmp_path / "started").exists():
            assert time.monotonic() < end
            time.sleep(0.05)
        process.send_signal(first)
        time.sleep(0.3)
        process.send_signal(second)
        assert process.wait(20) == 0
        assert (tmp_path / "released").exists()
    finally:
        process.kill()
        process.wait()
        process.stdout.close()


def test_installed_profiles_are_those_with_a_release():
    cluster = mock.Mock()
    cluster.helm.side_effect = lambda *a: f"lh-{a[2]}\n" if a[2].endswith(("core", "bi")) else ""
    assert cp.installed_profiles(cluster) == ["core", "bi"]
    cluster.guard.assert_called_once()


# ---------------------------------------------------------------- request protection


@pytest.fixture
def server(env_file):
    apply, _, _ = apply_of(env_file)
    apply.start = mock.Mock(return_value=True)
    server = cp.Server(apply.ports, apply)
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()
    thread.join()


def request(server, method, path, body=None, **headers):
    host = f"127.0.0.1:{server.server_port}"
    sent = {"Host": host, "Origin": f"http://{host}", "X-Token": server.token, "Content-Type": "application/json"}
    sent |= {k.replace("_", "-"): v for k, v in headers.items()}
    c = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
    try:
        c.request(method, path, body, {k: v for k, v in sent.items() if v is not None})
        r = c.getresponse()
        return r.status, r.read().decode(), r.headers
    finally:
        c.close()


def test_the_server_listens_on_loopback_and_the_token_is_new_each_start(server):
    assert server.server_address[0] == "127.0.0.1"
    assert server.url == f"http://127.0.0.1:{server.server_port}/#{server.token}"
    other = cp.Server(server.ports, server.apply)
    other.server_close()
    assert other.token != server.token


def test_the_page_and_the_state_serve_no_secret_and_no_token(server):
    status, page, headers = request(server, "GET", "/", X_Token=None, Origin=None)
    assert status == 200 and server.token not in page and "__NONCE__" not in page
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    status, state, _ = request(server, "GET", "/api/state", Origin=None)
    assert status == 200 and SECRET not in state and "grafana" in state
    assert json.loads(state)["flags"] == "http://localhost:8060/" and 'id="flags-link"' in page


@pytest.mark.parametrize(
    "headers",
    [
        {"X_Token": None},
        {"X_Token": "wrong"},
        {"Origin": None},
        {"Origin": "http://evil.example"},
        {"Origin": "null"},
        {"Host": "evil.example"},
    ],
)
def test_a_request_from_elsewhere_is_refused(server, env_file, headers):
    for path in ("/api/save", "/api/apply"):
        assert request(server, "POST", path, '{"changes": {"grafana": 3100}}', **headers)[0] == 403
    assert env_file.read_text() == ENV
    server.apply.start.assert_not_called()


@pytest.mark.parametrize("headers", [{"X_Token": None}, {"Host": "evil.example"}, {"Origin": "http://evil.example"}])
def test_reading_is_protected_too(server, headers):
    assert request(server, "GET", "/api/state", **headers)[0] == 403


def test_save_and_apply_over_http(server, env_file):
    status, body, _ = request(server, "POST", "/api/save", '{"changes": {"grafana": 9090}}')
    assert status == 422 and "duplicate" in json.loads(body)["errors"]["grafana"]
    status, body, _ = request(server, "POST", "/api/save", '{"changes": {"grafana": 3100}}')
    assert status == 200 and json.loads(body) == {"written": ["PORT_GRAFANA"]}
    assert request(server, "POST", "/api/apply", "{}")[0] == 202
    server.apply.start.return_value = False
    assert request(server, "POST", "/api/apply", "{}")[0] == 409
    server.apply.busy.acquire()
    assert request(server, "POST", "/api/save", '{"changes": {}}')[0] == 409
    server.apply.busy.release()


@pytest.mark.parametrize(
    "body, headers", [("nonsense", {}), ("[]", {}), ('{"changes": 1}', {}), ("{}", {"Content_Type": "text/plain"})]
)
def test_only_the_expected_body_is_taken(server, body, headers):
    assert request(server, "POST", "/api/save", body, **headers)[0] == 400
