"""NetworkPolicies (ADR-0010 s4, #328): each namespace denies all ingress, then each workload admits the callers
listed here, on those ports only. A new connection between pods needs a row, or it times out.

Not listed because the policy engine never blocks it: `make forward` (kubectl port-forward), kubelet probes,
`kubectl exec` and the API server's calls to cert-manager's webhook (the API server runs on the node's network).
Egress is not restricted.
"""

from __future__ import annotations

from collections.abc import Sequence

from .common import ns

# on every policy rendered here and on nothing else: `up` and `down` delete only policies that carry it
OWNER = "lakehouse/network-policy"

# workload (the `app.kubernetes.io/name` label of its pods) -> profile
WORKLOADS = {
    name: profile
    for profile, names in {
        "cert-manager": "cert-manager webhook cainjector",
        "core": "postgres polaris polaris-bootstrap polaris-catalog-init seaweedfs trino portal polaris-console "
        "flipt oauth2-proxy-flipt",
        "etl": "spark dagster-daemon dagster-webserver shop-api redpanda jupyterlab clickstream-producer",
        "governance": "keycloakx oauth2-proxy-dagster oauth2-proxy-jupyter audit-writer opensearch openmetadata "
        "openmetadata-ingestion governance-db",
        "bi": "cube superset superset-init bi-db",
        "ai": "chat rag-index ai-db",
        "obs": "prometheus grafana prometheus-postgres-exporter dagster-exporter obs-db",
    }.items()
    for name in names.split()
}

# destination -> [(container ports, callers)]. A workload may always reach itself (through its own Service name).
# `postgres` calls Cube and `audit-writer` calls OpenMetadata only for checks run with `kubectl exec` (demo-m4, smoke,
# demo-m3). JupyterLab has no row for `shop-api` or `redpanda` on purpose: the shared settings name both, but no
# notebook uses them.
ALLOW: dict[str, list[tuple[tuple[int, ...], str]]] = {
    "postgres": [
        (
            (5432,),
            "polaris polaris-bootstrap dagster-daemon dagster-webserver keycloakx openmetadata governance-db superset "
            "superset-init bi-db chat rag-index ai-db obs-db prometheus-postgres-exporter",
        )
    ],
    "polaris": [
        ((8181,), "trino spark dagster-daemon jupyterlab polaris-bootstrap polaris-catalog-init polaris-console"),
        # health and metrics
        ((8182,), "spark polaris-bootstrap polaris-catalog-init prometheus"),
    ],
    "seaweedfs": [
        ((8333,), "trino polaris polaris-catalog-init spark dagster-daemon jupyterlab"),
        ((9333,), "polaris-bootstrap polaris-catalog-init"),
        ((9327,), "prometheus"),
    ],
    "trino": [
        ((8080,), "dagster-daemon jupyterlab audit-writer cube"),
        (
            (8443,),
            "dagster-daemon jupyterlab audit-writer openmetadata-ingestion cube superset superset-init prometheus "
            "dagster-exporter",
        ),
    ],
    # the UI (4040) has no login, so no pod may reach it; `make forward` still does (ADR-0013)
    "spark": [((15002,), "dagster-daemon jupyterlab")],
    "dagster-daemon": [((4000,), "dagster-webserver")],
    "dagster-webserver": [((3000,), "oauth2-proxy-dagster openmetadata-ingestion dagster-exporter")],
    "shop-api": [((8000,), "dagster-daemon")],
    "redpanda": [
        ((9092,), "dagster-daemon spark clickstream-producer"),  # spark runs the clickstream stream
        ((9644,), "dagster-daemon clickstream-producer"),
    ],
    "jupyterlab": [((8888,), "oauth2-proxy-jupyter")],
    "keycloakx": [
        (
            (8080,),
            "trino dagster-daemon jupyterlab oauth2-proxy-dagster oauth2-proxy-jupyter audit-writer openmetadata "
            "portal openmetadata-ingestion cube superset chat grafana prometheus dagster-exporter polaris "
            "oauth2-proxy-flipt",
        )
    ],
    # the sign-in proxy, and the services that read flags (evaluation only, ADR-0018)
    "flipt": [((8080,), "oauth2-proxy-flipt chat dagster-daemon")],
    "audit-writer": [((8700,), "trino")],
    "opensearch": [((9200,), "openmetadata")],
    "openmetadata": [((8585,), "openmetadata-ingestion audit-writer portal")],  # portal: its proxy
    "cube": [((4000,), "chat superset"), ((15432,), "superset superset-init postgres")],
    "superset": [((8088,), "openmetadata-ingestion")],
    "prometheus": [((9090,), "grafana")],
    "prometheus-postgres-exporter": [((9187,), "prometheus")],
    "dagster-exporter": [((9400,), "prometheus")],
}


def _policy(name: str, profile: str, selector: dict, ingress: list[dict]) -> dict:
    return {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "NetworkPolicy",
        "metadata": {
            "name": name,
            "namespace": ns(profile),
            "labels": {"app.kubernetes.io/part-of": "lab", OWNER: "true"},
        },
        "spec": {"podSelector": selector, "policyTypes": ["Ingress"], "ingress": ingress},
    }


def _pods(workload: str) -> dict:
    return {"matchLabels": {"app.kubernetes.io/name": workload}}


def _peer(workload: str) -> dict:
    namespace = {"matchLabels": {"kubernetes.io/metadata.name": ns(WORKLOADS[workload])}}
    return {"namespaceSelector": namespace, "podSelector": _pods(workload)}


def network_policies(profiles: Sequence[str]) -> list[dict]:
    """One default-deny per profile's namespace, and one allow policy per workload of those profiles."""
    out = [_policy("default-deny-ingress", p, {}, []) for p in profiles]
    for workload, profile in WORKLOADS.items():
        if profile not in profiles:
            continue
        ingress = [{"from": [_peer(workload)]}]
        for ports, callers in ALLOW.get(workload, []):
            ingress.append(
                {
                    "from": [_peer(c) for c in callers.split()],
                    "ports": [{"protocol": "TCP", "port": port} for port in ports],
                }
            )
        out.append(_policy(workload, profile, _pods(workload), ingress))
    return out
