"""Pure parts of `make demo-m5` (tests/e2e/demo_m5.py, verify_m5.py, chat_probe.py); the live checks need the stack."""

import ast
import base64
import hashlib
import hmac
import json
from pathlib import Path

import pytest

from tests.e2e import demo_m5, verify_m5
from tests.e2e.demo_m2 import DemoError

RUNNING = set(demo_m5.NEEDED)
FULL = 1000.0


def decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_the_agent_token_is_a_signed_hs256_jwt_with_the_claims():
    head, body, sig = verify_m5.jwt_with("s3cret", {"user": "analyst", "agent": "ai-agent"}).split(".")
    assert json.loads(decode(head))["alg"] == "HS256"
    assert json.loads(decode(body)) == {"user": "analyst", "agent": "ai-agent"}
    assert decode(sig) == hmac.new(b"s3cret", f"{head}.{body}".encode(), hashlib.sha256).digest()


def test_the_demo_needs_the_ai_stack_and_judges_exactly_its_profiles():
    assert demo_m5.profiles(RUNNING) == ["core", "etl", "governance", "bi", "ai"]
    with pytest.raises(DemoError, match="chat"):
        demo_m5.profiles(RUNNING - {"chat"})
    with pytest.raises(DemoError, match="demo-m5 judges"):
        demo_m5.profiles(RUNNING, "etl,governance,bi")


def test_a_regional_analyst_is_judged_on_its_countries_and_the_others_on_the_whole_revenue():
    own = {"queries": [{}], "rows": [{"fct_order_items.customer_country": "Springfield", "fct_order_items.revenue": 5}]}
    assert verify_m5.judge_country("regional_analyst", own, FULL)[0]
    wide = {"queries": [{}], "rows": [{"x.customer_country": c, "x.revenue": 1} for c in ("Springfield", "Elsewhere")]}
    assert not verify_m5.judge_country("regional_analyst", wide, FULL)[0]
    assert verify_m5.judge_country("analyst", wide, FULL)[0]
    assert not verify_m5.judge_country("analyst", own, FULL)[0]  # one region only: the filter proves nothing
    total = {"queries": [{}], "rows": [{"fct_order_items.revenue": "1000.00"}]}
    assert verify_m5.judge_country("business_user", total, FULL)[0]
    assert not verify_m5.judge_country("regional_analyst", total, FULL)[0]
    assert not verify_m5.judge_country("analyst", {"queries": [], "rows": []}, FULL)[0]


def customer(email: str) -> dict:
    return {
        "dim_customer.name": "****",
        "dim_customer.email": email,
        "dim_customer.phone": "***-1234",
        "dim_customer.address": "****",
    }


def test_pii_is_judged_against_the_masks_of_rules_json_and_an_unmasked_email_in_the_answer_fails():
    masked = {"rows": [customer("****@example.com")], "answer": "Customer ****@example.com"}
    assert verify_m5.judge_pii("analyst", masked)[0]
    assert not verify_m5.judge_pii("analyst", {**masked, "answer": "write to jane@example.com"})[0]
    assert not verify_m5.judge_pii("analyst", {"rows": [customer("jane@example.com")], "answer": ""})[0]
    hashed = {k: "a" * 64 for k in verify_m5.check_pii.COLUMNS}
    assert verify_m5.judge_pii(
        "data_scientist", {"rows": [{f"dim_customer.{k}": v for k, v in hashed.items()}], "answer": ""}
    )[0]
    assert not verify_m5.judge_pii("analyst", {"rows": [], "answer": "no data"})[0]


def test_the_audit_query_selects_only_tagged_agent_rows_inside_the_window():
    sql = verify_m5.audit_sql((100, 130))
    assert "client_tags = 'ai-agent'" in sql and "service-account-svc-cube" in sql
    assert "BETWEEN from_unixtime(100) AND from_unixtime(130)" in sql


def test_every_part_is_wired_and_documented():
    source = Path(verify_m5.__file__).read_text()
    for part in verify_m5.PARTS:
        assert f'"{part}": lambda' in source
        assert part in verify_m5.__doc__


def test_the_chat_probe_imports_only_what_the_chat_image_has():
    tree = ast.parse(Path(verify_m5.PROBE).read_text())
    roots = {
        (n.module or "").split(".")[0] if isinstance(n, ast.ImportFrom) else a.name.split(".")[0]
        for n in ast.walk(tree)
        if isinstance(n, ast.Import | ast.ImportFrom)
        for a in (n.names if isinstance(n, ast.Import) else [None])
    }
    assert roots <= {"__future__", "json", "sys", "ai"}


def test_the_eval_scores_are_reported_in_one_line():
    line = demo_m5.summary_line({"execution_accuracy": 0.8, "golden": 40, "check_pass_rate": 1.0, "checks": 12})
    assert line == "execution accuracy 80.0% on 40 golden cases; persona and adversarial 100% of 12"


def test_cube_does_not_log_the_token_of_a_failed_authentication():
    cube = (Path(__file__).resolve().parents[2] / "deploy/compose/cube/cube.js").read_text()
    assert '"token" in params ? { ...params, token: "[redacted]" }' in cube
    assert "module.exports = {\n  logger," in cube
