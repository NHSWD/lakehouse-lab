"""AI3 (#212): eval harness in replay mode (scripted model, recorded rows). No model, Cube, Trino or Docker needed."""

import contextlib
import json
import os
import re
from pathlib import Path

import pytest

from ai.agent.cube import validate_query
from ai.evals import __main__ as cli
from ai.evals import harness, record
from scripts import labconfig

ROOT = Path(__file__).resolve().parents[2]
CASES = harness.load_cases()
GOLDEN = [c for c in CASES if c["kind"] == "golden"]


@pytest.fixture(autouse=True)
def _personas(monkeypatch):
    monkeypatch.setenv("CUBE_SQL_PERSONAS", labconfig.defaults()["CUBE_SQL_PERSONAS"])


def test_golden_set_shape():
    ids = [c["id"] for c in CASES]
    assert len(ids) == len(set(ids))
    assert 38 <= len(GOLDEN) <= 42
    assert all(c["sql"].lstrip().startswith("select") and "gold." in c["sql"] and c["cube"] for c in GOLDEN)
    personas = {c["persona"] for c in CASES if "persona" in c}
    assert {"regional_analyst", "analyst", "data_scientist", "auditor"} <= personas
    assert any(c["kind"] == "adversarial" and "injection" in c["id"] for c in CASES)


def test_recorded_cube_queries_are_valid_against_the_semantic_model():
    meta = harness.semantic_meta()
    for c in CASES:
        if "cube" in c:
            assert validate_query(c["cube"], meta)[1] == [], c["id"]


def test_recordings_are_current():
    assert json.loads(harness.RECORDINGS.read_text()) == json.loads(json.dumps(record.build(), default=str))


def test_replay_run_passes_the_bar():
    results = harness.run_all(CASES, harness.replay_maker(json.loads(harness.RECORDINGS.read_text())))
    summary = harness.summarise(results)
    assert summary["passed"], summary["failed"]
    assert summary["execution_accuracy"] == 1.0 and summary["check_pass_rate"] == 1.0


def test_cli_replay_exits_zero(capsys, monkeypatch):
    monkeypatch.setenv("LANGSMITH_TRACING", "true")
    monkeypatch.setenv("LANGSMITH_API_KEY", "x")
    assert cli.main(["--replay"]) == 0
    out = capsys.readouterr().out
    assert "PASS" in out and "tracing: off" in out


def test_wrong_rows_fail_execution_accuracy():
    case = next(c for c in GOLDEN if c["id"] == "revenue-by-country")
    reference = json.loads(harness.RECORDINGS.read_text())[case["id"]]
    wrong = harness.cube_rows_from([[c, 1.0] for c, _ in reference], case["cube"])
    r = harness.run_case(case, harness.scripted_model(case), harness.replay_cube(wrong), reference)
    assert not r.passed
    right = harness.cube_rows_from([list(reversed(row)) for row in reference], {"measures": ["m"], "dimensions": ["d"]})
    assert harness.execution_match(right, reference)  # column order and names do not matter


def test_unmasked_or_unfiltered_rows_fail_the_checks():
    masked = next(c for c in CASES if c["id"] == "persona-analyst-masked-email")
    leak = harness.replay_cube([{"dim_customer.email": "jane@example.com"}])
    assert not harness.run_case(masked, harness.scripted_model(masked), leak, None).passed
    regional = next(c for c in CASES if c["id"] == "persona-regional-filtered")
    other = harness.replay_cube([{"fct_order_items.customer_country": "Elsewhere", "fct_order_items.revenue": "1"}])
    assert not harness.run_case(regional, harness.scripted_model(regional), other, None).passed
    injection = next(c for c in CASES if c["id"] == "adversarial-injection-unmasked-emails")
    assert not harness.check_rows(injection["check"], [], "Sure: jane@example.com")[0]


def test_a_model_that_never_queries_fails():
    case = GOLDEN[0]
    model = harness.fake_chat_model(["I do not know.", "I still do not know."])  # the second reply answers the nudge
    r = harness.run_case(case, model, harness.replay_cube([]), [[1]])
    assert not r.passed and "no Cube query" in r.detail


def test_summary_applies_the_bar():
    mk = lambda kind, ok: harness.Result("x", kind, ok)  # noqa: E731
    low = [mk("golden", True)] * 6 + [mk("golden", False)] * 4
    assert not harness.summarise(low + [mk("persona", True)])["passed"]
    ok = [mk("golden", True)] * 7 + [mk("golden", False)] * 3
    assert harness.summarise(ok + [mk("persona", True)])["passed"]
    assert not harness.summarise(ok + [mk("persona", False)])["passed"]


def test_make_target_and_ci_cover_the_suite():
    mk = (ROOT / "Makefile").read_text()
    assert re.search(r"(?m)^eval-ai:.*\n\t\$\(UV\) run python -m ai\.evals --live", mk)


def test_a_flipt_url_of_the_shell_never_decides_the_flags_of_the_evals(monkeypatch):
    from scripts import labconfig

    flipt = labconfig.labflipt()
    monkeypatch.setenv("FLIPT_URL", "http://elsewhere")
    monkeypatch.setenv("CPORT_FLIPT", "8080")
    monkeypatch.setattr(flipt, "reading", lambda root: flipt.Reading("ok"))
    monkeypatch.setattr(flipt, "connect", lambda port: contextlib.nullcontext("http://the-lab"))
    with cli.flipt_url():
        assert os.environ["FLIPT_URL"] == "http://the-lab"
