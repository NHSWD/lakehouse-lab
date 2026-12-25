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
    "dagster": ("etl", "dagster-webserver"),
    "spark-ui": ("etl", "spark"),
    "jupyterlab": ("etl", "jupyterlab"),
    "keycloak": ("governance", "keycloak"),
    "openmetadata": ("governance", "openmetadata"),
    "oauth2-proxy-dagster": ("governance", "oauth2-proxy-dagster"),
    "oauth2-proxy-jupyter": ("governance", "oauth2-proxy-jupyter"),
    "superset": ("bi", "superset"),
    "cube-api": ("bi", "cube"),
    "chat": ("ai", "chat"),
    "prometheus": ("obs", "prometheus"),
    "grafana": ("obs", "grafana"),
}
CONTAINER_KEY = {
    "oauth2-proxy-dagster": "oauth2-proxy",
    "oauth2-proxy-jupyter": "oauth2-proxy",
}  # ports.toml [container]  # noqa: E501


def forward_plan(ports: dict, running: Sequence[str]) -> list[tuple[str, str, int, int]]:
    """(namespace, Service, host port, container port) for each forward of a running profile (ports.toml)."""
    host = {n: p for t in ports["profiles"].values() for n, p in t.items()}
    out = []
    for name, (prof, svc) in FORWARDS.items():
        key = CONTAINER_KEY.get(name, name)
        if prof in running and name in host and key in ports["container"]:
            out.append((ns(prof), svc, host[name], ports["container"][key]))
    return out


def start(c: Cluster, profiles: Sequence[str]) -> list[tuple[str, str, int, int, subprocess.Popen]]:
    """One `kubectl port-forward` on 127.0.0.1 per entry of the plan."""
    ports = tomllib.loads((c.root / "deploy" / "ports.toml").read_text())
    if "core" in profiles:
        c.write_host_ca()  # any checkout can forward: its host scripts verify Trino with this cluster's CA
    out = []
    for n, svc, hp, cp in forward_plan(ports, profiles):
        cmd = ["kubectl", "--context", CONTEXT, "-n", n, "port-forward", "--address", "127.0.0.1"]
        proc = subprocess.Popen([*cmd, f"svc/{svc}", f"{hp}:{cp}"], stdout=subprocess.DEVNULL)
        out.append((n, svc, hp, cp, proc))
    return out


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
        for *_, p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for *_, p in procs:
            p.terminate()
    return 0
