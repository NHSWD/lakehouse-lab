"""Pod hardening (#329): security contexts, read-only roots, API tokens, test hooks and namespace labels. The rendered
checks need helm and `make deps`, like test_k8s_drift.py; the CI chart job runs them."""

import io
import tarfile

import pytest

from scripts.kube.common import SUPPORTED
from scripts.kube.render import render_default_serviceaccount, render_namespace, strip_chart_tests
from tests.unit.test_k8s_drift import CHARTS, needs_charts, render

# (workload, container) -> why it may differ from the rule. A new entry needs a reason a reviewer accepts.
EXCEPTIONS: dict[tuple[str, str], str] = {}
# containers that must not write to their image (issue #329); the stateful and third-party servers are out of scope
READ_ONLY = ("wait-", "unflatten", "unzip-manifest", "audit-writer", "dagster-exporter", "shop-api", "login-proxy")
READ_ONLY += ("portal", "polaris-console")
# Prometheus discovers its scrape targets through the API; cert-manager's three are its operators (ADR-0015)
TOKEN_ACCOUNTS = {"prometheus", "lh-cert-manager", "lh-cert-manager-cainjector", "lh-cert-manager-webhook"}
TOKEN_FREE_ACCOUNTS = {None, "default", "seaweedfs"}  # their ServiceAccounts turn the automount off


@pytest.fixture(scope="module")
def pods():
    """workload -> its pod spec, of every profile with the on-demand Jobs switched on."""
    on = {
        "etl": ("--set", "workloads.clickstream-producer.enabled=true"),
        "governance": ("--set", "workloads.openmetadata-ingestion.enabled=true"),
    }
    return {
        d["metadata"]["name"]: d["spec"]["template"]["spec"]
        for chart in CHARTS
        for d in render(chart, *on.get(chart, ()))
        if d["kind"] in ("Deployment", "StatefulSet", "Job", "DaemonSet", "CronJob", "Pod")
    }


def every_container(pods):
    for workload, spec in pods.items():
        for c in spec.get("initContainers", []) + spec["containers"]:
            yield workload, c["name"], {**spec.get("securityContext", {}), **c.get("securityContext", {})}, c


def violations(ctx: dict) -> list[str]:
    """`ctx` is the effective context: the container's keys over the pod's."""
    caps = ctx.get("capabilities", {})
    rules = {
        "runAsNonRoot": ctx.get("runAsNonRoot") is True and bool(ctx.get("runAsUser")),
        "allowPrivilegeEscalation": ctx.get("allowPrivilegeEscalation") is False,
        "capabilities": caps.get("drop") == ["ALL"] and not caps.get("add"),
        "seccompProfile": ctx.get("seccompProfile", {}).get("type") == "RuntimeDefault",
        "privileged": not ctx.get("privileged"),
    }
    return [name for name, ok in rules.items() if not ok]


@needs_charts
def test_every_container_is_restricted_unless_recorded(pods):
    bad = {(w, name): v for w, name, ctx, _ in every_container(pods) if (v := violations(ctx))}
    assert set(bad) == set(EXCEPTIONS), bad


@needs_charts
def test_our_simple_containers_have_a_read_only_root(pods):
    found = {name: ctx for _, name, ctx, _ in every_container(pods) if name.startswith(READ_ONLY)}
    assert all(any(n.startswith(prefix) for n in found) for prefix in READ_ONLY), sorted(found)
    assert not [n for n, ctx in found.items() if ctx.get("readOnlyRootFilesystem") is not True]


@needs_charts
def test_only_prometheus_gets_an_api_token(pods):
    for workload, spec in pods.items():
        account = spec.get("serviceAccountName")
        if account not in TOKEN_ACCOUNTS:
            assert spec.get("automountServiceAccountToken") is False or account in TOKEN_FREE_ACCOUNTS, workload


@needs_charts
def test_the_seaweedfs_account_does_not_mount_its_token():
    (account,) = [d for d in render("core") if d["kind"] == "ServiceAccount" and d["metadata"]["name"] == "seaweedfs"]
    assert account["automountServiceAccountToken"] is False


@needs_charts
def test_seaweedfs_requires_jwts_and_lists_the_admin_callers():
    docs = render("core")
    (secret,) = [d for d in docs if d["kind"] == "Secret" and d["metadata"]["name"] == "seaweedfs-security-config"]
    toml = secret["stringData"]["security.toml"]
    for section in ("jwt.signing", "jwt.signing.read", "jwt.filer_signing", "jwt.filer_signing.read"):
        assert f"[{section}]" in toml
    (pod,) = [d for d in docs if d["kind"] == "Deployment" and d["metadata"]["name"] == "seaweedfs-all-in-one"]
    (container,) = pod["spec"]["template"]["spec"]["containers"]
    assert "-whiteList=127.0.0.1,${POD_IP}" in container["command"][-1]
    assert "/etc/seaweedfs/security.toml" in [m["mountPath"] for m in container["volumeMounts"]]


def test_the_default_account_does_not_mount_its_token():
    assert render_default_serviceaccount("core")["automountServiceAccountToken"] is False


@pytest.mark.parametrize("profile", SUPPORTED)
def test_namespaces_enforce_baseline_and_report_restricted(profile):
    labels = render_namespace(profile)["metadata"]["labels"]
    got = {k.removeprefix("pod-security.kubernetes.io/"): v for k, v in labels.items() if "pod-security" in k}
    assert got == {"enforce": "baseline", "warn": "restricted", "audit": "restricted"}


def test_fetched_charts_lose_their_test_hooks(tmp_path):
    archive = tmp_path / "c-1.0.0.tgz"
    names = ["c/Chart.yaml", "c/templates/deployment.yaml", "c/templates/tests/test-connection.yaml"]
    with tarfile.open(archive, "w:gz") as t:
        for name in names:
            info = tarfile.TarInfo(name)
            info.size = 1
            t.addfile(info, io.BytesIO(b"x"))
    strip_chart_tests(archive)
    with tarfile.open(archive) as t:
        assert t.getnames() == names[:2]
    assert list(tmp_path.iterdir()) == [archive]


@needs_charts
def test_no_chart_keeps_a_test_hook():
    for chart in CHARTS:
        hooks = [
            d["metadata"]["name"]
            for d in render(chart, "--skip-tests=false")
            if "test" in d["metadata"].get("annotations", {}).get("helm.sh/hook", "").split(",")
        ]
        assert not hooks, f"{chart}: {hooks} (run `make deps` to strip them)"
