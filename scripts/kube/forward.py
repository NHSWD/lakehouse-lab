"""Port forwards for the host ports of deploy/ports.toml."""

from __future__ import annotations

import subprocess
import tomllib
from collections.abc import Sequence

from .cluster import Cluster
from .common import CONTEXT, ns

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


def forward(c: Cluster, profiles: Sequence[str]) -> int:
    c.guard()
    ports = tomllib.loads((c.root / "deploy" / "ports.toml").read_text())
    procs = []
    try:
        for n, svc, hp, cp in forward_plan(ports, profiles):
            procs.append(
                subprocess.Popen(
                    [
                        "kubectl",
                        "--context",
                        CONTEXT,
                        "-n",
                        n,
                        "port-forward",
                        "--address",
                        "127.0.0.1",
                        f"svc/{svc}",
                        f"{hp}:{cp}",
                    ],
                    stdout=subprocess.DEVNULL,
                )
            )
            print(f"http://127.0.0.1:{hp} -> {n}/{svc}:{cp}")
        for p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
    return 0
