"""Port forwards for the host ports of deploy/ports.toml."""

from __future__ import annotations

import contextlib
import socket
import subprocess
import time
import tomllib
from collections.abc import Iterator, Sequence

from .cluster import Cluster
from .common import CONTEXT, Refused, ns

# host port name (deploy/ports.toml) -> (profile, Service, container port name); the container port is CPORT_<same name>
FORWARDS = {
    "seaweedfs-master": ("core", "seaweedfs"),
    "seaweedfs-volume": ("core", "seaweedfs"),
    "seaweedfs-filer": ("core", "seaweedfs"),
    "seaweedfs-s3": ("core", "seaweedfs-s3"),
    "polaris-api": ("core", "polaris"),
    "polaris-mgmt": ("core", "polaris-mgmt"),
    "trino": ("core", "trino"),
    "trino-https": ("core", "trino"),
    "postgres": ("core", "postgres"),
    "portal": ("core", "portal"),
    "polaris-console": ("core", "polaris-console"),
    "dagster": ("etl", "dagster-webserver"),
    "spark-ui": ("etl", "spark"),
    "jupyterlab": ("etl", "jupyterlab"),
    "keycloak": ("governance", "keycloak"),
    "openmetadata": ("governance", "portal-openmetadata"),  # through its proxy (ADR-0017)
    "oauth2-proxy-dagster": ("governance", "oauth2-proxy-dagster"),
    "oauth2-proxy-jupyter": ("governance", "oauth2-proxy-jupyter"),
    "superset": ("bi", "superset"),
    "cube-api": ("bi", "cube"),
    "chat": ("ai", "chat"),
    "prometheus": ("obs", "prometheus"),
    "grafana": ("obs", "grafana"),
}
RETRY_SECONDS = 5
MAX_FAILURES = 24  # in a row, so about 2 minutes: long enough for a replaced pod to become ready

CONTAINER_KEY = {
    "oauth2-proxy-dagster": "oauth2-proxy",
    "oauth2-proxy-jupyter": "oauth2-proxy",
    "openmetadata": "om-proxy",
}  # ports.toml [container]  # noqa: E501
# the Services that are not in the namespace of their host port's profile
SERVED_BY = {"openmetadata": "core"}


def forward_plan(ports: dict, running: Sequence[str]) -> list[tuple[str, str, int, int]]:
    """(namespace, Service, host port, container port) for each forward of a running profile (ports.toml)."""
    host = {n: p for t in ports["profiles"].values() for n, p in t.items()}
    out = []
    for name, (prof, svc) in FORWARDS.items():
        key = CONTAINER_KEY.get(name, name)
        if prof in running and name in host and key in ports["container"]:
            out.append((ns(SERVED_BY.get(name, prof)), svc, host[name], ports["container"][key]))
    return out


def start(c: Cluster, profiles: Sequence[str]) -> list[tuple[str, str, int, int, subprocess.Popen]]:
    """One `kubectl port-forward` on 127.0.0.1 per entry of the plan."""
    ports = tomllib.loads((c.root / "deploy" / "ports.toml").read_text())
    if "core" in profiles:
        c.write_host_ca()  # any checkout can forward: its host scripts verify Trino with this cluster's CA
    return [(n, svc, hp, cp, _spawn(n, svc, hp, cp)) for n, svc, hp, cp in forward_plan(ports, profiles)]


def _spawn(namespace: str, svc: str, host_port: int, container_port: int) -> subprocess.Popen:
    cmd = ["kubectl", "--context", CONTEXT, "-n", namespace, "port-forward", "--address", "127.0.0.1"]
    return subprocess.Popen([*cmd, f"svc/{svc}", f"{host_port}:{container_port}"], stdout=subprocess.DEVNULL)


def keep_up(procs: list[tuple[str, str, int, int, subprocess.Popen]]) -> None:
    """Restarts a forward that ended (kubectl exits once its pod is replaced) until every one has given up.
    `procs` is updated in place, so the caller can stop what is running."""
    failures = [0] * len(procs)
    while any(f < MAX_FAILURES for f in failures):
        time.sleep(RETRY_SECONDS)
        for i, (n, svc, hp, cp, proc) in enumerate(procs):
            if failures[i] >= MAX_FAILURES:
                continue
            if proc.poll() is None:
                failures[i] = 0
                continue
            failures[i] += 1
            if failures[i] == MAX_FAILURES:
                print(f"port {hp} ({n}/{svc}): gave up; rerun make forward", flush=True)
                continue
            if failures[i] == 1:
                print(f"port {hp} ({n}/{svc}): forward ended, restarting", flush=True)
            procs[i] = (n, svc, hp, cp, _spawn(n, svc, hp, cp))


def listening(port: int) -> bool:
    with socket.socket() as s:
        s.settimeout(1)
        return s.connect_ex(("127.0.0.1", port)) == 0


@contextlib.contextmanager
def forwarding(c: Cluster, profiles: Sequence[str], timeout: float = 60) -> Iterator[None]:
    """The forwards for the length of a block. A port that already answers is refused: it may not be the cluster."""
    ports = tomllib.loads((c.root / "deploy" / "ports.toml").read_text())
    busy = [hp for _, _, hp, _ in forward_plan(ports, profiles) if listening(hp)]
    if busy:
        raise Refused(f"ports {busy} are in use: stop make forward first")
    procs = start(c, profiles)
    try:
        end = time.monotonic() + timeout
        for n, svc, hp, _, proc in procs:
            while not listening(hp):
                if proc.poll() is not None or time.monotonic() > end:
                    raise Refused(f"port-forward {n}/svc/{svc} did not open port {hp}")
                time.sleep(0.2)
        yield
    finally:
        for *_, proc in procs:
            proc.terminate()
        for *_, proc in procs:
            proc.wait()


def forward(c: Cluster, profiles: Sequence[str]) -> int:
    c.guard()
    procs = []
    try:
        procs = start(c, profiles)
        for n, svc, hp, cp, _ in procs:
            print(f"http://127.0.0.1:{hp} -> {n}/{svc}:{cp}")
        for _, svc, hp, _, _ in procs:
            if svc == "portal":  # last, so that it is the line to click
                print(f"Overview: http://localhost:{hp}")
        keep_up(procs)
    except KeyboardInterrupt:
        pass
    finally:
        for *_, p in procs:
            p.terminate()
    return 0
