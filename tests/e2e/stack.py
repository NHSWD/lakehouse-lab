"""The running stack as the verify and demo scripts see it: exec, logs, ps and memory (issue #233).

`STACK=compose` (default) talks to Docker Compose, `STACK=k8s` to the minikube cluster of `make up` (ADR-0010).
Services keep their Compose names on both. Stdlib only; kubectl is pinned to the context `minikube` and refused for any
other cluster (scripts/k8s.py). K8s memory needs metrics-server;
of the one-off `run`s only the clickstream producer exists there.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import subprocess
import tomllib
from collections.abc import Iterable, Iterator, Mapping, Sequence
from pathlib import Path

from scripts import k8s

ROOT = Path(__file__).resolve().parents[2]
COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
SIZES = {"B": 1, "kB": 10**3, "KiB": 2**10, "MB": 10**6, "MiB": 2**20, "GB": 10**9, "GiB": 2**30}
K8S_SIZES = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30}
DECIMAL_SIZES = {"K": 10**3, "M": 10**6, "G": 10**9}
SERVICES = k8s.SERVICES  # Compose service -> profile (= namespace) on K8s
# where the chart's workload is not named after the Compose service, or is not a Deployment
WORKLOADS = {
    "seaweedfs": "seaweedfs-all-in-one",
    "trino": "trino-coordinator",
    "openmetadata-server": "openmetadata",
}
STATEFULSETS = {"postgres", "redpanda", "keycloak", "opensearch"}
JOBS = k8s.JOBS


class StackError(RuntimeError):
    pass


def parse_size(value: str) -> int:
    """`docker stats` size such as "812.4MiB" -> bytes."""
    number = value.rstrip("BkKMGi")
    return int(float(number) * SIZES[value[len(number) :]])


def quantity(value: str) -> int:
    """A Kubernetes memory quantity such as "1536Mi" -> bytes."""
    for suffix, factor in (K8S_SIZES | DECIMAL_SIZES).items():
        if value.endswith(suffix):
            return int(float(value[: -len(suffix)]) * factor)
    return int(value)


def _run(argv: Sequence[str], timeout: int, stdin: str | None = None, env: Mapping | None = None):
    return subprocess.run(
        list(argv), input=stdin, capture_output=True, text=True, timeout=timeout, check=False, env=env
    )


def _checked(p: subprocess.CompletedProcess, what: str) -> str:
    if p.returncode != 0:
        raise StackError(f"{what} failed (exit {p.returncode}):\n{p.stderr.strip()[-3000:]}")
    return p.stdout


def _json_lines(text: str) -> list[dict]:
    return [json.loads(line) for line in text.splitlines() if line.strip()]


class Compose:
    """`docker compose` with the given profiles; `env` is added to the environment Compose renders the file with."""

    def __init__(self, profiles: Iterable[str], env: Mapping[str, str] | None = None):
        self.profiles, self.env = list(profiles), dict(env or {})

    def compose(self, *args: str, stdin: str | None = None, timeout: int = 900, env: Mapping | None = None):
        argv = ["docker", "compose", "-f", str(COMPOSE), *[a for p in self.profiles for a in ("--profile", p)], *args]
        extra = self.env | dict(env or {})
        return _run(argv, timeout, stdin, os.environ | extra if extra else None)

    def exec(self, service: str, *cmd: str, stdin: str | None = None, env: Mapping | None = None, timeout: int = 900):
        """`env` reaches the command in the container by name (`-e NAME`), so no value is on the command line."""
        flags = [a for name in env or {} for a in ("-e", name)]
        return self.compose("exec", "-T", *flags, service, *cmd, stdin=stdin, env=env, timeout=timeout)

    def run(self, service: str, *args: str, options: Sequence[str] = (), timeout: int = 900):
        """A one-off container of `service`."""
        return self.compose("run", "--rm", "--no-deps", *options, service, *args, timeout=timeout)

    def logs(self, service: str, since: str, timeout: int = 600):
        return self.compose("logs", "--no-color", "--since", since, service, timeout=timeout)

    def ps(self, service: str | None = None, *, all: bool = False) -> list[dict]:
        args = ["ps", *(["-a"] if all else []), "--format", "json", *([service] if service else [])]
        return _json_lines(_checked(self.compose(*args), "docker compose ps"))

    def memory(self, ids: Mapping[str, str]) -> dict[str, int]:
        """service -> bytes in use now. `ids` maps the `Name` of a ps row -> service."""
        p = _run(["docker", "stats", "--no-stream", "--format", "{{json .}}", *ids], 60)
        rows = _json_lines(_checked(p, "docker stats"))
        return {ids[r["Name"]]: parse_size(r["MemUsage"].split("/")[0].strip()) for r in rows}

    def address(self, service: str, container_port: str) -> str:
        """host:port under which the host reaches a published port."""
        return _checked(self.compose("port", service, str(container_port)), "docker compose port").strip()


@functools.cache
def _require_minikube() -> None:
    try:
        k8s.Cluster().guard()
    except k8s.Refused as e:
        raise StackError(str(e)) from e


class K8s:
    """The minikube cluster. A `ps` row has the keys of a Compose row; `Name` is "<namespace>/<pod>"."""

    def __init__(self):
        _require_minikube()

    def kubectl(self, *args: str, stdin: str | None = None, timeout: int = 900):
        return _run(["kubectl", "--context", k8s.CONTEXT, *args], timeout, stdin)

    def target(self, service: str) -> tuple[str, str]:
        """(namespace, kind/workload) of a Compose service."""
        if service not in SERVICES:
            raise StackError(f"no K8s workload for service {service!r}")
        kind = "statefulset" if service in STATEFULSETS else "job" if service in JOBS else "deployment"
        return k8s.ns(SERVICES[service]), f"{kind}/{WORKLOADS.get(service, service)}"

    def exec(self, service: str, *cmd: str, stdin: str | None = None, env: Mapping | None = None, timeout: int = 900):
        """`kubectl exec` has no `-e`: each `env` value is one line of stdin, read before the command starts."""
        namespace, target = self.target(service)
        if env:
            reads = "".join(f"IFS= read -r {name}; export {name}; " for name in env)
            cmd = ("sh", "-c", reads + 'exec "$@"', "sh", *cmd)
            stdin = "".join(f"{value}\n" for value in env.values()) + (stdin or "")
        flags = ["-i"] if stdin is not None else []
        return self.kubectl("-n", namespace, "exec", *flags, target, "--", *cmd, stdin=stdin, timeout=timeout)

    def run(self, service: str, *args: str, options: Sequence[str] = (), timeout: int = 900):
        """Only the clickstream producer: it has no pod here, but its image and environment are the daemon's."""
        if service != "clickstream-producer" or options:
            raise StackError(f"a one-off run of {service!r} is not supported on K8s")
        return self.exec("dagster-daemon", "python", "-m", "ingestion.clickstream", *args, timeout=timeout)

    def logs(self, service: str, since: str, timeout: int = 600):
        namespace, target = self.target(service)
        return self.kubectl("-n", namespace, "logs", target, f"--since-time={since}", timeout=timeout)

    def ps(self, service: str | None = None, *, all: bool = False) -> list[dict]:
        out = _checked(self.kubectl("get", "pods", "-A", "-o", "json", timeout=60), "kubectl get pods")
        names = {workload: name for name, workload in WORKLOADS.items()}
        rows = []
        for pod in json.loads(out)["items"]:
            meta, status = pod["metadata"], pod["status"]
            if not meta["namespace"].startswith(k8s.NS_PREFIX):
                continue
            owner = (meta.get("ownerReferences") or [{"kind": "", "name": meta["name"]}])[0]
            workload = owner["name"].rsplit("-", 1)[0] if owner["kind"] == "ReplicaSet" else owner["name"]
            name = names.get(workload, workload)
            done = status["phase"] in ("Succeeded", "Failed")
            if (service and name != service) or (done and not all):
                continue
            ready = any(c["type"] == "Ready" and c["status"] == "True" for c in status.get("conditions", []))
            ended = [c["state"].get("terminated") for c in status.get("containerStatuses", [])]
            rows.append(
                {
                    "Name": f"{meta['namespace']}/{meta['name']}",
                    "Service": name,
                    "State": "exited" if done else "running" if status["phase"] == "Running" else "created",
                    "Health": "" if done else "healthy" if ready else "unhealthy",
                    "ExitCode": next((t["exitCode"] for t in ended if t), 0),
                }
            )
        return rows

    def limits(self) -> dict[str, int]:
        """service -> memory limit in bytes, summed over the containers of its running pods."""
        rows = {row["Name"]: row["Service"] for row in self.ps()}
        pods = json.loads(_checked(self.kubectl("get", "pods", "-A", "-o", "json", timeout=60), "kubectl get pods"))
        out: dict[str, int] = {}
        for pod in pods["items"]:
            meta = pod["metadata"]
            if service := rows.get(f"{meta['namespace']}/{meta['name']}"):
                limits = [c.get("resources", {}).get("limits", {}) for c in pod["spec"]["containers"]]
                out[service] = out.get(service, 0) + sum(quantity(x.get("memory", "0")) for x in limits)
        return out

    def memory(self, ids: Mapping[str, str]) -> dict[str, int]:
        """service -> bytes in use now (`kubectl top`), summed over its containers and pods."""
        p = self.kubectl("top", "pods", "-A", "--containers", "--no-headers", timeout=60)
        used: dict[str, int] = {}
        for line in _checked(p, "kubectl top").splitlines():
            namespace, pod, _, _, value = line.split()
            if service := ids.get(f"{namespace}/{pod}"):
                used[service] = used.get(service, 0) + int(value[:-2]) * K8S_SIZES[value[-2:]]
        return used

    def address(self, service: str, container_port: str) -> str:
        """The `make forward` address of a container port."""
        ports = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())
        for _, svc, host, port in k8s.forward_plan(ports, k8s.SUPPORTED):
            if svc == service and port == int(container_port):
                return f"127.0.0.1:{host}"
        raise StackError(f"make forward does not forward {service}:{container_port}")


@contextlib.contextmanager
def forwarded(profiles: Iterable[str]) -> Iterator[None]:
    """A demo on minikube: `STACK=k8s` and the port forwards of core plus `profiles` for the length of the block."""
    before = os.environ.get("STACK")
    os.environ["STACK"] = "k8s"
    try:
        cluster = k8s.Cluster()
        cluster.guard()
        with k8s.forwarding(cluster, list(dict.fromkeys(["core", *profiles]))):
            yield
    except k8s.Refused as e:
        raise StackError(str(e)) from e
    finally:
        if before is None:
            del os.environ["STACK"]
        else:
            os.environ["STACK"] = before


def backend(profiles: Iterable[str], env: Mapping[str, str] | None = None) -> Compose | K8s:
    """The backend named by `STACK`; `profiles` and `env` only matter to Compose."""
    name = os.environ.get("STACK") or "compose"
    if name == "compose":
        return Compose(profiles, env)
    if name == "k8s":
        return K8s()
    raise StackError(f"STACK must be compose or k8s, not {name!r}")
