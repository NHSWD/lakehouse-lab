"""NetworkPolicies of scripts/kube/network.py: default deny per namespace and an allow list without typos."""

import re
from pathlib import Path

import pytest

from scripts.kube.common import SUPPORTED, Refused, ns
from scripts.kube.network import ALLOW, WORKLOADS, network_policies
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
    ]


def test_smoke_fails_when_a_forbidden_connection_is_not_dropped():
    cluster = Cluster("forbidden postgres:5432 was not dropped (exit 0)")
    with pytest.raises(Refused, match="was not dropped"):
        SecuritySmoke(cluster, ["core"]).network_policies_enforced()
