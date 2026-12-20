"""The stack backend of the verify and demo scripts (tests/e2e/stack.py); no Docker, no cluster."""

import contextlib
import json
import os
import subprocess

import pytest

from tests.e2e import stack
from tests.unit.test_k8s_drift import MAP


@pytest.fixture
def calls(monkeypatch):
    """Record every command; `calls.out` is the stdout of the next ones."""

    class Calls(list):
        out, code = "", 0

    seen = Calls()

    def run(argv, **kwargs):
        seen.append((argv, kwargs))
        return subprocess.CompletedProcess(argv, seen.code, seen.out, "boom")

    monkeypatch.setattr(stack.subprocess, "run", run)
    monkeypatch.setattr(stack, "_require_minikube", lambda: None)
    monkeypatch.delenv("STACK", raising=False)
    return seen


def test_compose_is_the_default_and_keeps_the_commands(calls):
    s = stack.backend(("core", "etl"))
    base = ["docker", "compose", "-f", str(stack.COMPOSE), "--profile", "core", "--profile", "etl"]
    s.exec("postgres", "psql", env={"PGPASSWORD": "pw"})
    s.run("openmetadata-ingestion", "--verify", options=("-T",))
    s.logs("cube", "2026-01-01T00:00:00Z")
    s.ps("rag-index", all=True)
    assert [argv for argv, _ in calls] == [
        [*base, "exec", "-T", "-e", "PGPASSWORD", "postgres", "psql"],
        [*base, "run", "--rm", "--no-deps", "-T", "openmetadata-ingestion", "--verify"],
        [*base, "logs", "--no-color", "--since", "2026-01-01T00:00:00Z", "cube"],
        [*base, "ps", "-a", "--format", "json", "rag-index"],
    ]
    assert calls[0][1]["env"]["PGPASSWORD"] == "pw"
    assert calls[1][1]["env"] is None


def test_compose_memory_and_errors(calls):
    calls.out = json.dumps({"Name": "x-trino-1", "MemUsage": "1.5GiB / 2GiB"})
    assert stack.backend(()).memory({"x-trino-1": "trino"}) == {"trino": 3 * 2**29}
    calls.code = 1
    with pytest.raises(stack.StackError, match="boom"):
        stack.backend(()).ps()


def test_unknown_stack_is_refused(monkeypatch):
    monkeypatch.setenv("STACK", "swarm")
    with pytest.raises(stack.StackError, match="swarm"):
        stack.backend(())


def test_k8s_workloads_match_the_charts():
    """The same map the drift test renders the charts against."""
    for service, (chart, kind, name, *_) in MAP.items():
        assert stack.SERVICES[service] == chart, service
        namespace, target = stack.K8s.target(None, service)
        assert (namespace, target) == (f"lakehouse-{chart}", f"{kind.lower()}/{name}"), service


def test_k8s_exec_keeps_secrets_off_the_command_line(calls, monkeypatch):
    monkeypatch.setenv("STACK", "k8s")
    stack.backend(()).exec("postgres", "psql", "-c", "SELECT 1", env={"PGPASSWORD": "s3cret"}, stdin="more")
    argv, kwargs = calls[0]
    assert argv[:7] == ["kubectl", "--context", "minikube", "-n", "lakehouse-core", "exec", "-i"]
    assert "statefulset/postgres" in argv and argv[-3:] == ["psql", "-c", "SELECT 1"]
    assert "s3cret" not in " ".join(argv) and kwargs["input"] == "s3cret\nmore"


def test_k8s_env_lines_reach_the_command_and_leave_the_rest_of_stdin(calls, monkeypatch):
    monkeypatch.setenv("STACK", "k8s")
    stack.backend(()).exec("postgres", "sh", "-c", 'printf "%s|" "$A"; cat', env={"A": r" a\b "}, stdin="rest")
    argv, kwargs = calls[0]
    monkeypatch.undo()
    local = argv[argv.index("--") + 1 :]
    p = subprocess.run(local, input=kwargs["input"], capture_output=True, text=True, check=True)
    assert p.stdout == r" a\b |rest"


def pod(namespace, name, owner, phase="Running", ready=True, exit_code=None):
    state = {"terminated": {"exitCode": exit_code}} if exit_code is not None else {"running": {}}
    return {
        "metadata": {"namespace": namespace, "name": name, "ownerReferences": [{"kind": owner[0], "name": owner[1]}]},
        "status": {
            "phase": phase,
            "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"state": state}],
        },
    }


def test_k8s_ps_and_memory_use_compose_service_names(calls, monkeypatch):
    monkeypatch.setenv("STACK", "k8s")
    calls.out = json.dumps(
        {
            "items": [
                pod("lakehouse-core", "trino-coordinator-abc-1", ("ReplicaSet", "trino-coordinator-abc")),
                pod("lakehouse-core", "postgres-0", ("StatefulSet", "postgres"), ready=False),
                pod("lakehouse-ai", "rag-index-x", ("Job", "rag-index"), "Succeeded", False, 0),
                pod("kube-system", "coredns-1", ("ReplicaSet", "coredns-abc")),
            ]
        }
    )
    s = stack.backend(())
    rows = s.ps()
    assert [(r["Service"], r["Health"]) for r in rows] == [("trino", "healthy"), ("postgres", "unhealthy")]
    (job,) = s.ps("rag-index", all=True)
    assert (job["State"], job["ExitCode"]) == ("exited", 0)
    calls.out = (
        "lakehouse-core trino-coordinator-abc-1 trino-coordinator 5m 100Mi\n"
        "lakehouse-core trino-coordinator-abc-1 sidecar 1m 1Gi\n"
        "kube-system coredns-1 coredns 1m 20Mi\n"
    )
    assert s.memory({r["Name"]: r["Service"] for r in rows}) == {"trino": 100 * 2**20 + 2**30}


def test_k8s_address_is_the_forwarded_port_and_only_the_producer_runs_one_off(calls, monkeypatch):
    monkeypatch.setenv("STACK", "k8s")
    s = stack.backend(())
    assert s.address("dagster-webserver", "3000").startswith("127.0.0.1:")
    with pytest.raises(stack.StackError):
        s.run("openmetadata-ingestion")
    s.run("clickstream-producer", "--events", "5")
    argv = calls[-1][0]
    assert "deployment/dagster-daemon" in argv and argv[-4:] == ["-m", "ingestion.clickstream", "--events", "5"]


@pytest.mark.parametrize("before", [None, "compose"])
def test_forwarded_points_at_minikube_for_the_block_only(monkeypatch, before):
    seen = []

    @contextlib.contextmanager
    def forwarding(cluster, profiles):
        seen.append(profiles)
        yield

    monkeypatch.setattr(stack.k8s.Cluster, "guard", lambda self: None)
    monkeypatch.setattr(stack.k8s, "forwarding", forwarding)
    monkeypatch.delenv("STACK", raising=False)
    if before:
        monkeypatch.setenv("STACK", before)
    with stack.forwarded(["core", "etl"]):
        assert os.environ["STACK"] == "k8s"
    assert seen == [["core", "etl"]] and os.environ.get("STACK") == before


def test_limits_are_summed_per_service(monkeypatch):
    pod = {
        "metadata": {"namespace": "lakehouse-core", "name": "trino-1"},
        "spec": {"containers": [{"resources": {"limits": {"memory": "1Gi"}}}, {"resources": {}}]},
    }
    monkeypatch.setattr(stack.K8s, "__init__", lambda self: None)
    monkeypatch.setattr(stack.K8s, "ps", lambda self: [{"Name": "lakehouse-core/trino-1", "Service": "trino"}])
    done = subprocess.CompletedProcess([], 0, json.dumps({"items": [pod]}), "")
    monkeypatch.setattr(stack.K8s, "kubectl", lambda self, *a, **k: done)
    assert stack.K8s().limits() == {"trino": 2**30}
