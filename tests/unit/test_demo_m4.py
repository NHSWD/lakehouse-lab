"""Pure parts of `make demo-m4` (tests/e2e/demo_m4.py, verify_m4.py); the live checks need the stack."""

import base64
import hashlib
import hmac
import json

import pytest

from tests.e2e import demo_m4, verify_m4
from tests.e2e.demo_m2 import DemoError

BASE = {"trino", "dagster-daemon", "keycloak", "superset", "cube"}


def decode(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def test_persona_token_is_a_signed_hs256_jwt_with_the_user():
    header, payload, signature = verify_m4.jwt("s3cret", "analyst").split(".")
    assert json.loads(decode(header))["alg"] == "HS256"
    assert json.loads(decode(payload))["user"] == "analyst"
    assert decode(signature) == hmac.new(b"s3cret", f"{header}.{payload}".encode(), hashlib.sha256).digest()


def test_parity_accepts_the_same_number_in_each_client_format():
    assert verify_m4.same([1067518.0, "1067518.00", "1067518"])
    assert not verify_m4.same([100, "101", 100])


def test_ram_deviation_is_measured_from_the_range_of_the_docker_stats_samples():
    assert verify_m4.deviation(105, [100, 110, 102]) == 0
    assert verify_m4.deviation(80, [110, 100]) == pytest.approx(0.2)
    assert verify_m4.deviation(121, [100, 110]) == pytest.approx(0.1)


def test_every_governed_measure_of_the_models_is_in_the_parity_check():
    from semantic.compile import load_cubes

    governed = {(c, m["name"]) for c, cube in load_cubes().items() for m in cube.get("measures", [])}
    checked = {(cube, m) for cube, (measures, _) in verify_m4.METRICS.items() for m in measures}
    # completed_orders only exists as the denominator of aov
    assert governed - checked == {("fct_order_items", "completed_orders")}
    assert checked <= governed


def test_obs_is_judged_only_when_requested_and_then_it_must_run():
    subset = "etl,governance,bi"
    assert demo_m4.profiles(BASE, subset) == ["core", "etl", "governance", "bi"]
    assert demo_m4.profiles(BASE | {"grafana"}, subset)[-1] != "obs"
    assert demo_m4.profiles(BASE | {"grafana", "prometheus"})[-1] == "obs"
    with pytest.raises(DemoError, match="grafana"):  # an exited Grafana must not drop its checks
        demo_m4.profiles(BASE)
    with pytest.raises(DemoError, match="cube"):
        demo_m4.profiles(BASE - {"cube"}, subset)


def test_audit_check_can_be_limited_to_the_superset_run():
    assert "BETWEEN from_unixtime(100) AND from_unixtime(130)" in verify_m4.audit_sql(60, (100, 130))
    assert "INTERVAL '60' MINUTE" in verify_m4.audit_sql(60)


def test_report_keeps_the_ram_table_a_table():
    ram = ["| service | x | y | z |", "| cube | 1 | 1 | 0% |"]
    text = demo_m4.render([("a", True, "d")], [], None, ["memory"], ram)
    assert "| service | x | y | z |\n|---|---|---|---|\n| cube |" in text
    assert "pipeline skipped" in text
