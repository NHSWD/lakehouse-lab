"""NetworkPolicies of scripts/kube/network.py: default deny per namespace and an allow list without typos."""

import json
import os
import re
import socket
import subprocess
from collections import defaultdict
from pathlib import Path

import pytest

from scripts.kube.cluster import Cluster as KubeCluster
from scripts.kube.common import SUPPORTED, Refused, ns
from scripts.kube.network import ALLOW, OWNER, WORKLOADS, network_policies
from scripts.kube.smoke import Smoke
from scripts.kube.smoke.base import script as pod_script
from scripts.kube.smoke.security import SecuritySmoke

ROOT = Path(__file__).resolve().parents[2]


def policies(*profiles):
    return {(p["metadata"]["namespace"], p["metadata"]["name"]): p["spec"] for p in network_policies(profiles)}


def callers(spec, port):
    return {
        peer["podSelector"]["matchLabels"]["app.kubernetes.io/name"]
        for rule in spec["ingress"]
        if port in [p["port"] for p in rule.get("ports", [])]
        for peer in rule["from"]
    }


def test_every_namespace_denies_ingress_by_default():
    got = policies(*SUPPORTED)
    for p in SUPPORTED:
        spec = got[ns(p), "default-deny-ingress"]
        assert spec == {"podSelector": {}, "policyTypes": ["Ingress"], "ingress": []}


def test_only_the_given_profiles_are_rendered_and_callers_elsewhere_stay_allowed():
    got = policies("core")
    assert {namespace for namespace, _ in got} == {ns("core")}
    assert "jupyterlab" in callers(got[ns("core"), "trino"], 8443)


def test_allow_list_names_only_known_workloads():
    named = set(ALLOW) | {c for rules in ALLOW.values() for _, names in rules for c in names.split()}
    assert named <= set(WORKLOADS)


@pytest.mark.parametrize("workload", ["jupyterlab", "shop-api", "trino", "grafana"])
def test_database_is_closed_to_workloads_without_a_database(workload):
    assert workload not in callers(policies("core")[ns("core"), "postgres"], 5432)


@pytest.mark.parametrize(
    ("caller", "destination", "port"),
    [("spark", "redpanda", 9092), ("polaris-bootstrap", "postgres", 5432)],  # both found missing by a live run
)
def test_flows_no_setting_names_stay_allowed(caller, destination, port):
    assert caller in callers(policies(*SUPPORTED)[ns(WORKLOADS[destination]), destination], port)


@pytest.mark.parametrize(("destination", "port"), [("shop-api", 8000), ("redpanda", 9092), ("redpanda", 9644)])
def test_jupyterlab_may_not_reach_the_sources(destination, port):
    got = callers(policies(*SUPPORTED)[ns("etl"), destination], port)
    assert got and "jupyterlab" not in got


def test_every_policy_carries_the_owner_label():
    assert all(p["metadata"]["labels"][OWNER] == "true" for p in network_policies(SUPPORTED))


class PolicyCluster:
    """A runner that lists `owned` policies and `namespaces`, and records what is applied and deleted. `helm status`
    finds the profiles in `releases` and fails with `status_error` for the rest."""

    def __init__(self, owned=(), namespaces=(), releases=(), status_error="Error: release: not found"):
        self.owned, self.namespaces = owned, namespaces
        self.releases, self.status_error = releases, status_error
        self.calls, self.applied, self.deleted = [], [], []

    def __call__(self, argv, stdin, timeout):
        self.calls.append(list(argv))
        if "get-contexts" in argv:
            return 0, "minikube\n", ""
        if "nodes" in argv:
            return 0, "node/minikube\n", ""
        if "get" in argv and "namespaces" in argv:
            return 0, "".join(f"namespace/{n}\n" for n in self.namespaces), ""
        if "get" in argv and "networkpolicy" in argv:
            assert argv[argv.index("-l") + 1] == f"{OWNER}=true", "only our own policies may be listed"
            return 0, "".join(f"{namespace} {name}\n" for namespace, name in self.owned), ""
        if "delete" in argv and "networkpolicy" in argv:
            self.deleted.append((argv[argv.index("-n") + 1], argv[argv.index("networkpolicy") + 1]))
        if "apply" in argv:
            self.applied += json.loads(stdin)["items"]
        if argv[0] == "helm" and "status" in argv:
            found = argv[argv.index("status") + 1].removeprefix("lh-") in self.releases
            return (0, "deployed", "") if found else (1, "", self.status_error)
        return 0, "", ""


def up_core(runner, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("POLARIS_CATALOG=lakehouse\n")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))
    c = KubeCluster(runner=runner)
    for name in ("start_minikube", "enable_metrics", "guard", "pin_recreate", "create_flags"):
        monkeypatch.setattr(c, name, lambda *a: None)
    monkeypatch.setattr(c, "secrets_encrypted", lambda: True)
    monkeypatch.setattr(c, "mem_total", lambda: 64 * 2**30)
    monkeypatch.setattr(c, "sync_images", lambda *a: {})
    monkeypatch.setattr(c, "config_objects", lambda profiles: [])
    monkeypatch.setattr(c, "trino_config", lambda src, values: src)
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    c.up(["core"])


def test_up_refreshes_every_lab_namespace_and_prunes_only_stale_policies(tmp_path, monkeypatch):
    core, etl = ns("core"), ns("etl")
    owned = [(core, "trino"), (core, "removed-workload"), (etl, "jupyterlab"), (ns("ai"), "chat"), ("other", "trino")]
    runner = PolicyCluster(owned, namespaces=[core, etl])
    up_core(runner, tmp_path, monkeypatch)
    applied = {o["metadata"]["namespace"] for o in runner.applied if o["kind"] == "NetworkPolicy"}
    assert applied == {core, etl}
    assert runner.deleted == [(core, "removed-workload"), (ns("ai"), "chat")]


def test_up_prunes_nothing_where_it_leaves_a_release_as_it_is(tmp_path, monkeypatch):
    """The pods there may still run under a renamed workload's old name; its rules are refreshed all the same."""
    core, etl = ns("core"), ns("etl")
    owned = [(core, "removed-workload"), (etl, "old-name"), (ns("ai"), "chat")]
    runner = PolicyCluster(owned, namespaces=[core, etl], releases=["core", "etl"])
    up_core(runner, tmp_path, monkeypatch)
    assert runner.deleted == [(core, "removed-workload"), (ns("ai"), "chat")]
    assert etl in {o["metadata"]["namespace"] for o in runner.applied if o["kind"] == "NetworkPolicy"}


def test_up_prunes_only_its_own_profiles_when_helm_cannot_say_what_else_is_installed(tmp_path, monkeypatch):
    owned = [(ns("core"), "removed-workload"), (ns("etl"), "old-name")]
    runner = PolicyCluster(owned, status_error="Kubernetes cluster unreachable")
    up_core(runner, tmp_path, monkeypatch)
    assert runner.deleted == owned[:1]


def test_down_removes_our_policies_of_the_given_profiles():
    owned = [(ns("core"), "trino"), (ns("core"), "default-deny-ingress"), (ns("etl"), "spark")]
    runner = PolicyCluster(owned)
    KubeCluster(runner=runner).down(["core"])
    assert runner.deleted == owned[:2]
    runner = PolicyCluster(owned)
    KubeCluster(runner=runner).down()
    assert runner.deleted == owned


def test_a_peer_is_one_workload_of_one_namespace():
    for spec in policies(*SUPPORTED).values():
        for rule in spec["ingress"]:
            for peer in rule["from"]:
                assert set(peer) == {"namespaceSelector", "podSelector"}


def test_every_wait_for_of_a_chart_is_allowed():
    """An init container that waits for a service it may not reach would hang `make up`."""
    found = 0
    for values in ROOT.glob("deploy/k8s/*/values.yaml"):
        workload = None
        for line in values.read_text().splitlines():
            if m := re.match(r"  ([a-z][a-z-]*):", line):
                workload = m[1]
            if workload not in WORKLOADS:
                continue
            waits = [(h, int(p)) for h, p in re.findall(r"name: wait-[^}]*http: \"http://([a-z-]+)[^:]*:(\d+)", line)]
            waits += [(h, 5432) for h in re.findall(r"name: wait-[^}]*pg: ([a-z-]+)", line)]
            waits += [(h, int(p)) for h, p in re.findall(r"name: wait-[^}]*tcp: ([a-z-]+), port: (\d+)", line)]
            for host, port in waits:
                destination = {"keycloak": "keycloakx", "polaris-mgmt": "polaris"}.get(host, host)
                allowed = {c for ports, names in ALLOW[destination] if port in ports for c in names.split()}
                assert workload in allowed | {destination}, f"{workload} -> {host}:{port}"
                found += 1
    assert found > 15


class Cluster:
    def __init__(self, answer):
        self.answer, self.calls, self.root = answer, [], ROOT

    def env_file(self):
        return str(ROOT / ".env.example")

    def kubectl(self, *args, **kwargs):
        self.calls.append(args)
        return self.answer + "\n"


def test_smoke_probes_within_and_across_namespaces():
    cluster = Cluster("ok")
    SecuritySmoke(cluster, ["core", "etl"]).network_policies_enforced()
    assert [(c[1], c[3]) for c in cluster.calls] == [
        (ns("core"), "deploy/trino-coordinator"),
        (ns("etl"), "deploy/jupyterlab"),
        (ns("etl"), "deploy/jupyterlab"),
    ]


def test_smoke_fails_when_a_forbidden_connection_is_not_dropped():
    cluster = Cluster("forbidden postgres:5432 was not dropped (exit 0)")
    with pytest.raises(Refused, match="was not dropped"):
        SecuritySmoke(cluster, ["core"]).network_policies_enforced()


class Anything:
    """Stands for any answer a smoke check reads from the host."""

    def __getitem__(self, key):
        return self

    get = __getitem__

    def __contains__(self, item):
        return True

    def __iter__(self):
        return iter(())


# in-cluster Service names that differ from the workload's name
SERVICE_NAMES = {
    "keycloak": "keycloakx",
    "openmetadata-server": "openmetadata",
    "seaweedfs-s3": "seaweedfs",
    "trino-coordinator": "trino",
}


def in_pod_calls(monkeypatch) -> list[tuple[str, str]]:
    """(workload, script) of everything the profile smokes run in a pod, with the cluster and the host faked."""
    ran = []

    def sh(self, profile, target, script, *args, stdin=None, python=False):
        for i, arg in enumerate(args, 1):
            script = script.replace(f"${i}", arg)
        name = target.split("/")[1]
        ran.append((SERVICE_NAMES.get(name, name), f"{script}\n{stdin or ''}"))
        return '{"status": "green"}' if "_cluster/health" in script else "9"

    cluster = Cluster("")
    smoke = Smoke(cluster, list(SUPPORTED))
    smoke.env = defaultdict(lambda: "x", CPORT_CUBE_SQL="15432")
    fakes = {
        "sh": sh,
        "url": lambda self, service, path="", **kw: path,
        "get": lambda self, *a, **kw: "{}",
        "get_json": lambda self, *a, **kw: Anything(),
        "http": lambda self, *a, **kw: (200, "", ""),
        "openmetadata_sso": lambda self, persona: None,
        "polaris_console": lambda self: None,  # asks from the host
        "proxy_admits_only": lambda self, proxy, admitted: None,
        "check_script": lambda self, name: None,
        "buckets": lambda self: None,
        "vending": lambda self: None,  # asks from the host
        "flipt": lambda self: None,  # calls Flipt inside its own pod, and the proxy from the host
        "portal": lambda self: None,  # asks from the host
        "prometheus": lambda self, want: None,  # asks from the host, and would wait for targets
        "websocket_accepts_other_cookies": lambda self: None,  # connects from the host
        "ok": lambda self, msg: None,
        "fail": lambda self, msg: None,  # the answers are fake: only what is called matters
    }
    for name, fake in fakes.items():
        monkeypatch.setattr(Smoke, name, fake, raising=False)
    monkeypatch.setenv("SMOKE_AI_OLLAMA", "skip")
    for profile in SUPPORTED[1:]:  # cert-manager: ca() asks the API server only
        getattr(smoke, profile)()
    return ran


def test_every_service_a_smoke_script_names_admits_its_pod(monkeypatch):
    """Finds URLs and psql `host= port=` written in the scripts, not addresses read from the pod's environment."""
    found, denied = set(), []
    for caller, script in in_pod_calls(monkeypatch):
        for host, port in re.findall(r"(?:https?://|host=)([a-z][a-z0-9-]*)(?::| port=)(\d+)", script):
            destination = SERVICE_NAMES.get(host, host)
            if destination in ("localhost", caller):
                continue
            found.add((caller, destination))
            if not any(int(port) in ports and caller in names.split() for ports, names in ALLOW.get(destination, [])):
                denied.append(f"{caller} -> {host}:{port}")
    assert not denied
    assert {("audit-writer", "keycloakx"), ("superset", "cube"), ("postgres", "cube")} <= found


# Stand-ins for `timeout` and `getent` (macOS has neither as used here). Connections are real; only a dropped packet,
# which a test cannot produce, is faked: the host `dropped` ends like a timeout.
STUBS = {
    "timeout": 'shift\ncase "$*" in *"/dev/tcp/dropped/"*) exit 124;; esac\nexec "$@"\n',
    "getent": '[ "$2" != unresolvable ]\n',
}


@pytest.fixture
def probe(tmp_path):
    """Run `PROBE` in bash: `probe(allowed_host, allowed_port, forbidden_host, forbidden_port)` -> its output."""
    for name, body in STUBS.items():
        (tmp_path / name).write_text("#!/bin/sh\n" + body)
        (tmp_path / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}

    def run(*args):
        argv = ["bash", "-c", pod_script("probe.sh"), "bash", *map(str, args)]
        return subprocess.run(argv, env=env, capture_output=True, text=True, timeout=30, check=True).stdout.strip()

    return run


@pytest.fixture
def ports():
    """A port that accepts connections and one that refuses them."""
    with socket.socket() as listening, socket.socket() as bound:
        listening.bind(("127.0.0.1", 0))
        listening.listen()
        bound.bind(("127.0.0.1", 0))  # bound but not listening: refused, and nobody else can take it
        yield listening.getsockname()[1], bound.getsockname()[1]


def test_the_probe_passes_only_when_the_forbidden_connection_times_out(probe, ports):
    opens, _ = ports
    assert probe("127.0.0.1", opens, "dropped", 5432) == "ok"


@pytest.mark.parametrize(("index", "code"), [(0, 0), (1, 1)], ids=["opened", "refused"])
def test_the_probe_rejects_a_forbidden_connection_that_was_not_dropped(probe, ports, index, code):
    opens, target = ports[0], ports[index]
    got = probe("127.0.0.1", opens, "127.0.0.1", target)
    assert got == f"forbidden 127.0.0.1:{target} was not dropped (exit {code})"


def test_the_probe_stops_when_the_allowed_port_does_not_open(probe, ports):
    _, refused = ports
    assert probe("127.0.0.1", refused, "dropped", 5432) == f"allowed 127.0.0.1:{refused} did not open"


def test_the_probe_stops_when_the_forbidden_name_does_not_resolve(probe, ports):
    opens, _ = ports
    assert probe("127.0.0.1", opens, "unresolvable", 5432) == "forbidden unresolvable does not resolve"


class Kube(Cluster):
    """Answers by verb: the in-pod script and the probe pod's log."""

    def __init__(self, exec_out="done", logs_out="done"):
        super().__init__("")
        self.out = {"exec": exec_out, "logs": logs_out, "get": "chrislusf/seaweedfs:x"}

    def kubectl(self, *args, **kwargs):
        self.calls.append((args, kwargs.get("stdin")))
        return self.out.get(args[2], "") + "\n"


def test_smoke_probes_the_master_from_a_pod_taken_for_a_listed_caller():
    cluster = Kube()
    SecuritySmoke(cluster, ["core"]).seaweedfs_auth()
    (manifest,) = [json.loads(stdin) for args, stdin in cluster.calls if args[2] == "apply"]
    assert manifest["metadata"]["labels"]["app.kubernetes.io/name"] in ALLOW["seaweedfs"][1][1].split()
    assert manifest["spec"]["securityContext"]["seccompProfile"] == {"type": "RuntimeDefault"}
    assert cluster.calls[-1][0][2:4] == ("delete", "pod")


@pytest.mark.parametrize("where", ["exec_out", "logs_out"])
def test_smoke_fails_when_seaweedfs_answers_without_a_login(where):
    cluster = Kube(**{where: "http://seaweedfs answered 200\ndone"})
    with pytest.raises(Refused, match="answered 200"):
        SecuritySmoke(cluster, ["core"]).seaweedfs_auth()
