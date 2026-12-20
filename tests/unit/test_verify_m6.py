import json
import subprocess

import pytest

from tests.e2e import demo_m6, stack, verify_m6
from tests.e2e.demo_m2 import DemoError


def state(**over):
    base = {
        "gold": {"dim_date": {"rows": 3, "checksum": "AA=="}},
        "metrics": {"analyst funnel.conversion": "0.5"},
        "access": {"auditor dim_customer": "denied"},
        "audit": ["analyst svc svc -"],
    }
    return base | over


def test_equal_snapshots_have_no_difference():
    other = state(metrics={"analyst funnel.conversion": "0.5000000001"})
    assert not any(verify_m6.differences(state(), other).values())


def test_differences_name_the_entry_and_a_missing_section():
    other = state(gold={"dim_date": {"rows": 3, "checksum": "BB=="}}, audit=["analyst svc svc ai-agent"])
    del other["access"]
    diff = verify_m6.differences(state(), other)
    assert diff["gold"] == ["dim_date"]
    assert diff["access"] == ["(section missing)"]
    assert len(diff["audit"]) == 2
    assert not diff["metrics"]
    assert "DIFFERENT" in verify_m6.report(state(), other, diff)


def test_audit_needs_every_persona_and_the_agent():
    svc = verify_m6.SVC_CUBE
    rows = [[p, svc, svc, tag or None] for p, tag in verify_m6.required_audit()]
    lines = verify_m6.audit_rows([*rows, ["somebody", svc, svc, None]])
    assert verify_m6.audit_complete(lines)
    assert not any(line.startswith("somebody") for line in lines)
    assert not verify_m6.audit_complete(lines[1:])


def test_checksum_sql_ignores_column_order():
    loaded = ["b", "_ingested_at", "a", "_source_file"]
    assert verify_m6.checksum_sql("t", loaded) == verify_m6.checksum_sql("t", ["a", "b"])


@pytest.mark.parametrize(
    ("listing", "clean"),
    [('{"valid":[{"Name":"minikube"}]}', False), ('{"valid":[],"invalid":[]}', True), ("", True)],
)
def test_demo_m6_needs_no_minikube_cluster(listing, clean):
    run = lambda *a: (0, listing, "")  # noqa: E731
    if clean:
        demo_m6.require_clean(run)
    else:
        with pytest.raises(DemoError):
            demo_m6.require_clean(run)


def test_memory_tables_sum_per_namespace():
    budgets = {"profiles": {p: 1 for p in stack.k8s.SUPPORTED}, "k8s": {"requests": {}}}
    budgets["k8s"]["requests"] = dict(budgets["profiles"])
    res = {"trino": ("lakehouse-core", demo_m6.quantity("1Gi"), demo_m6.quantity("2048Mi"))}
    text = "\n".join(demo_m6.memory_tables(res, {"trino": 2**29}, budgets))
    assert "| lakehouse-core | trino | 1024 | 2048 | 512 |" in text
    assert "| core | 1.00 | 1 | 2.00 | 1 | 0.50 |" in text


@pytest.mark.parametrize(
    ("returncode", "stderr", "ok"),
    [(1, "pods is forbidden: exceeded quota: budget", True), (0, "", False), (1, "connection refused", False)],
)
def test_quota_checks_need_the_quota_to_refuse_the_pod(returncode, stderr, ok):
    budgets = {"profiles": {p: 2.5 for p in demo_m6.k8s.SUPPORTED}}
    status = {"hard": {"limits.memory": "2560Mi"}, "used": {"limits.memory": "1Gi"}}

    def kubectl(*args, stdin=None, timeout=0):
        if "get" in args:
            return subprocess.CompletedProcess(args, 0, json.dumps({"status": status}), "")
        assert "--dry-run=server" in args and '"2561Mi"' in stdin
        return subprocess.CompletedProcess(args, returncode, "", stderr)

    checks = demo_m6.quota_checks(budgets, kubectl)
    assert len(checks) == len(demo_m6.k8s.SUPPORTED)
    assert all(passed is ok for _, passed, _ in checks)
