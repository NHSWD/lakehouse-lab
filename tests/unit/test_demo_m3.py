"""The judging logic of `make demo-m3` (tests/e2e/demo_m3.py, verify_m3.py); no Docker."""

import shutil
import subprocess
from pathlib import Path

import pytest

from scripts import budget
from tests.e2e import demo_m3, demo_m4, verify_m3

ROOT = Path(__file__).resolve().parents[2]
ISSUER = "http://localhost:8180/realms/lakehouse"
AUTH = f"{ISSUER}/protocol/openid-connect/auth?client_id=oauth2-proxy-dagster&x=1"


def test_parse_lines_keeps_only_check_lines():
    out = "ok: a thing\nFAIL: b thing -> boom\nnoise\npersonas ok\n"
    assert demo_m3.parse_lines(out) == [("a thing", True), ("b thing -> boom", False)]


def test_a_criterion_needs_every_matching_line_to_pass_and_at_least_one_line():
    lines = [("analyst sees masked PII", True), ("regional_analyst sees masked PII", False)]
    wanted = (("masked", "sees masked PII"), ("absent", "never printed"))
    assert [c[1] for c in demo_m3.criteria("", lines, wanted)] == [False, False]
    assert [c[1] for c in demo_m3.criteria("", lines[:1], wanted)] == [True, False]


def test_script_checks_fail_on_exit_code_or_empty_output():
    ok = [("x", True)]
    assert demo_m3.script_checks("personas", 0, ok, "")[1]
    assert not demo_m3.script_checks("personas", 1, ok, "")[1]
    assert not demo_m3.script_checks("personas", 0, [], "")[1]
    assert not demo_m3.script_checks("personas", 0, [("x", False)], "")[1]


def test_every_criterion_text_is_printed_by_a_check_script():
    source = {
        "personas": (ROOT / "governance" / "check_personas.py").read_text(),
        "audit": (ROOT / "governance" / "check_audit.py").read_text(),
    }
    for needle in (n for _, n in demo_m3.PERSONA_CRITERIA):
        assert needle.split("{")[0] in source["personas"], needle
    for needle in (n for _, n in demo_m3.AUDIT_CRITERIA):
        assert needle in source["audit"], needle


def test_sso_needs_the_login_redirect_of_the_proxys_own_client():
    assert demo_m3.sso_check("dagster", 302, AUTH, 200, ISSUER)[1]
    assert demo_m3.sso_check("dagster", 403, AUTH, 200, ISSUER)[1]
    assert not demo_m3.sso_check("dagster", 200, AUTH, 200, ISSUER)[1]
    assert not demo_m3.sso_check("jupyter", 302, AUTH, 200, ISSUER)[1]
    assert not demo_m3.sso_check("dagster", 302, AUTH, 500, ISSUER)[1]


def gate(**over):
    base = {
        "contract": {
            "exit": 1,
            "statuses": {"daily_revenue": "error"},
            "messages": {"daily_revenue": "This model has an enforced contract that failed."},
            "tail": "",
            "rows_before": 7,
            "rows_after": 7,
        },
        "gate": {
            "exit": 1,
            "statuses": {
                "orders": "success",
                "accepted_values_orders_status": "fail",
                "daily_revenue": "skipped",
                "orders_by_status": "skipped",
            },
            "messages": {},
            "tail": "",
        },
    }
    return {k: base[k] | over.get(k, {}) for k in base}


def test_gate_passes_when_the_contract_fails_and_the_gold_models_are_skipped():
    assert all(ok for _, ok, _ in demo_m3.gate_checks(gate()))


@pytest.mark.parametrize(
    "over",
    [
        {"contract": {"statuses": {"daily_revenue": "success"}, "exit": 0}},
        {"contract": {"rows_after": 0}},
        {"gate": {"statuses": {"orders": "success", "t": "fail", "daily_revenue": "success"}}},
        {"gate": {"statuses": {"orders": "success", "daily_revenue": "skipped", "orders_by_status": "skipped"}}},
    ],
)
def test_gate_fails_when_a_stage_does_not_stop(over):
    assert not all(ok for _, ok, _ in demo_m3.gate_checks(gate(**over)))


def test_verify_statuses_name_nodes_by_their_resource_name():
    run = {
        "results": [
            {"unique_id": "model.lakehouse.orders", "status": "success", "message": "OK"},
            {"unique_id": "test.lakehouse.unique_orders_order_id.abc123", "status": "pass", "message": None},
        ]
    }
    assert verify_m3.statuses(run) == {"orders": "success", "unique_orders_order_id": "pass"}
    assert verify_m3.messages(run)["unique_orders_order_id"] == ""


def test_patch_replaces_exactly_one_occurrence(tmp_path):
    f = tmp_path / "schema.yml"
    f.write_text("a: 1\nb: 2\n")
    verify_m3.patch(f, "a: 1", "a: 9")
    assert f.read_text() == "a: 9\nb: 2\n"
    with pytest.raises(SystemExit):
        verify_m3.patch(f, "zzz", "y")
    verify_m3.patch(f, "2", "3", after="b:")
    assert f.read_text() == "a: 9\nb: 3\n"


def test_the_breaks_still_match_the_dbt_project():
    gold = (ROOT / "transform/models/gold/schema.yml").read_text()
    silver = (ROOT / "transform/models/silver/schema.yml").read_text()
    for text, (old, _, after) in ((gold, verify_m3.CONTRACT_BREAK), (silver, verify_m3.TEST_BREAK)):
        assert old in text.partition(after)[2]
    # the contract column sits inside daily_revenue, before the next model starts
    block = gold.partition("- name: daily_revenue")[2].partition("\n  - name: ")[0]
    assert "data_type: bigint" in block


def test_gate_selection_is_the_silver_model_and_the_gold_models_that_read_only_it():
    gold = ROOT / "transform/models/gold"
    for name in ("daily_revenue", "orders_by_status"):
        assert "ref('orders')" in (gold / f"{name}.sql").read_text()
        assert name in verify_m3.GATE_SELECT


def test_memory_report_flags_a_profile_over_budget_by_more_than_15_percent():
    table = budget.Table({"core": 5.5, "etl": 7, "governance": 6})
    per = {"trino": ("core", 2 * budget.GIB, 1), "spark": ("etl", 3 * budget.GIB, 1)}
    rendered = budget.Report(["core", "etl"], per, [], 20 * budget.GIB, table)
    lines = demo_m3.memory_report({"trino": 7 * budget.GIB, "spark": budget.GIB}, {"trino": 1, "spark": 1}, rendered)
    verdicts = [line for line in lines if line.startswith(("| core | 7", "| etl | 1"))]
    assert "OVER" in verdicts[0] and "within" in verdicts[1]


def test_rejects_bad_scale():
    assert shutil.which("python3")
    p = subprocess.run(
        ["python3", "-m", "tests.e2e.demo_m3", "--orders", "0"], capture_output=True, text=True, cwd=ROOT, check=False
    )
    assert p.returncode == 2


def fake_metadata(monkeypatch, ingest_code=0, out="ok: pii classification on silver.customers: []\n"):
    out += "ok: lineage landing -> bronze -> silver -> gold.fct_order_items\n"
    out += "ok: 2 Superset dashboard(s) trace to gold\n"
    calls = []
    monkeypatch.setattr(demo_m3.demo_m2, "env_path", lambda: demo_m3.ROOT / ".env.example")  # a checkout has no .env
    monkeypatch.setattr(demo_m3, "run_script", lambda args: calls.append(args) or (ingest_code, "log\nboom\n"))
    done = subprocess.CompletedProcess([], 0, out, "")
    monkeypatch.setattr(demo_m3.demo_m2, "on_stack", lambda *a, **k: calls.append(a) or done)
    return calls


def test_the_catalog_checks_ingest_first_and_then_verify(monkeypatch):
    calls = fake_metadata(monkeypatch)
    for checks in (demo_m3.metadata_checks(), demo_m4.metadata_checks()):
        assert all(ok for _, ok, _ in checks), checks
    assert calls[0][-1] == "metadata-ingest" and calls[1][-1] == "--verify"


def test_the_catalog_checks_fail_when_the_ingestion_or_a_line_is_missing(monkeypatch):
    calls = fake_metadata(monkeypatch, ingest_code=1)
    ((_, ok, detail),) = demo_m3.metadata_checks()
    assert not ok and detail == "boom" and len(calls) == 1
    fake_metadata(monkeypatch, out="")
    assert [ok for _, ok, _ in demo_m3.metadata_checks()] == [True, False, True]
