"""Constants, the Refused error, the command runner and profile and context checks."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
CONTEXT = "minikube"
NODE = "minikube"
KUBERNETES_VERSION = "v1.37.0"  # also pinned in ci.yml and k8s-nightly.yml (tests/unit/test_k8s.py)
RENAMED = {
    "seaweedfs-s3": "core"
}  # hostnames in .env that name a chart Service, not a service of SERVICES (ADR-0010 s4)
# service name (the hostname in .env URLs) -> profile (= namespace); tests/e2e/stack.py shares this map (ADR-0011 s4)
SERVICES = {
    name: profile
    for profile, names in {
        "core": "postgres polaris polaris-bootstrap polaris-catalog-init seaweedfs trino portal polaris-console "
        "flipt oauth2-proxy-flipt",
        "etl": "spark dagster-daemon dagster-webserver shop-api redpanda jupyterlab clickstream-producer",
        "governance": "keycloak oauth2-proxy-dagster oauth2-proxy-jupyter audit-writer opensearch openmetadata-server",
        "bi": "cube superset superset-init",
        "ai": "chat rag-index",
        "obs": "prometheus grafana postgres-exporter dagster-exporter",
    }.items()
    for name in names.split()
}
JOBS = {"polaris-bootstrap", "polaris-catalog-init", "clickstream-producer", "superset-init", "rag-index"}  # one-shots
CERT_MANAGER = "cert-manager"  # no service of the lab: the CA every `up` installs before core (ADR-0015)
SUPPORTED = (CERT_MANAGER, "core", "etl", "governance", "bi", "ai", "obs")
GIB = 2**30
MIB = 2**20
NS_PREFIX = "lakehouse-"


# runner(argv, input_text, timeout) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], "str | None", int], "tuple[int, str, str]"]


class Refused(Exception):
    pass


def run(argv: Sequence[str], stdin: str | None = None, timeout: int = 900) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout}s"
    return p.returncode, p.stdout, p.stderr


def normalize_profiles(raw: str) -> list[str]:
    names = [p for p in re.split(r"[,\s]+", raw.strip()) if p]
    for p in names:
        if not re.fullmatch(r"[a-z][a-z0-9-]*", p):
            raise Refused(f"invalid profile name {p!r}")
        if p not in SUPPORTED:
            raise Refused(f"profile {p!r} is not available on Kubernetes yet (supported: {', '.join(SUPPORTED)})")
    # #345: every set has core and governance; Trino, BI and Grafana log in through Keycloak
    names += [CERT_MANAGER, "core", "governance"]
    return [p for p in SUPPORTED if p in names]


def require_minikube(contexts: Sequence[str], nodes: Sequence[str]) -> None:
    """The only guard that matters for safety: nothing runs against a cluster that is not the local minikube."""
    if CONTEXT not in contexts:
        raise Refused(f"kubectl context {CONTEXT!r} does not exist (run make up to start minikube)")
    if list(nodes) != [NODE]:
        raise Refused(f"context {CONTEXT!r} points at nodes {list(nodes)}, expected exactly [{NODE!r}]; refusing")


def ns(profile: str) -> str:
    return NS_PREFIX + profile
