"""M4 (issue #183): every persona logs in to Superset through Keycloak and opens the sales and funnel dashboards;
the auditor opens the audit dashboard only (#433).

Needs the stack up with `etl`, `governance` and `bi`, the pipeline run, and Chromium for Playwright:
    uv run --group e2e playwright install chromium
    uv run --group e2e pytest tests/e2e/test_superset_m4.py
Reads LAKEHOUSE_ENV_FILE (default: the repo-root .env). Not part of `make test` (testpaths is tests/unit).
"""

from __future__ import annotations

import os
import re
import time
import uuid
from pathlib import Path

import pytest

from scripts.gen_env import read_values

pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[2]
ENV = read_values(Path(os.environ.get("LAKEHOUSE_ENV_FILE", ROOT / ".env")).read_text())
SUPERSET = f"http://localhost:{ENV['PORT_SUPERSET']}"
# dashboard slug -> number of charts (deploy/config/superset/assets)
DASHBOARDS = {"sales": 6, "funnel": 6}
AUDIT_CHARTS = 4  # the auditor's dashboard; no other persona is shown it
VIEWERS = ("data_engineer", "analyst", "regional_analyst", "data_scientist", "business_user")
# the regional_analyst row filter (deploy/config/trino/rules.json)
REGION = {"Springfield", "Riverton", "Fairview", "Lakeside"}
CHART_TIMEOUT = 180


def keycloak_login(page, persona: str) -> None:
    page.goto(f"{SUPERSET}/login/keycloak?next=")
    page.fill("#username", persona)
    page.fill("#password", ENV[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"])
    page.click("#kc-login")
    page.wait_for_url(re.compile(re.escape(SUPERSET) + r"/(?!oauth-authorized).*"))


def api(page, path: str):
    return page.request.get(f"{SUPERSET}{path}")


def open_dashboard(page, slug: str, count: int, may_be_empty: bool = False) -> dict[str, list[dict]]:
    """Opens a dashboard and returns slice name -> rows of every chart, as the browser received them."""
    charts = api(page, f"/api/v1/dashboard/{slug}/charts")
    assert charts.ok, f"{slug}: HTTP {charts.status}"
    names = {c["form_data"]["slice_id"]: c["slice_name"] for c in charts.json()["result"]}
    assert len(names) == count, names
    rows: dict[str, list[dict]] = {}
    errors: list[str] = []

    def on_response(response) -> None:
        if "/api/v1/chart/data" not in response.url:
            return
        slice_id = (response.request.post_data_json or {}).get("form_data", {}).get("slice_id")
        name = names.get(slice_id, str(slice_id))
        if response.status != 200:
            errors.append(f"{name}: HTTP {response.status} {response.text()[:300]}")
            return
        rows[name] = response.json()["result"][0]["data"]

    page.on("response", on_response)
    page.goto(f"{SUPERSET}/superset/dashboard/{slug}/")
    deadline = time.monotonic() + CHART_TIMEOUT
    while len(rows) < count and not errors and time.monotonic() < deadline:
        # charts below the fold load when they are scrolled into view
        page.mouse.wheel(0, 600)
        page.wait_for_timeout(500)
    page.remove_listener("response", on_response)
    assert not errors, f"{slug}: {errors}"
    assert set(rows) == set(names.values()), f"{slug}: no data for {sorted(set(names.values()) - set(rows))}"
    assert may_be_empty or all(rows.values()), f"{slug}: empty charts {sorted(n for n, r in rows.items() if not r)}"
    return rows


@pytest.fixture(scope="module")
def browser_context_args(browser_context_args):
    return {**browser_context_args, "viewport": {"width": 1600, "height": 2000}}


@pytest.fixture(scope="module")
def figures() -> dict[str, dict]:
    """persona -> dashboard -> chart rows, filled by test_persona_loads_every_chart and compared afterwards."""
    return {}


@pytest.mark.parametrize("persona", VIEWERS)
def test_persona_loads_every_chart(persona, page, figures):
    keycloak_login(page, persona)
    figures[persona] = {slug: open_dashboard(page, slug, count) for slug, count in DASHBOARDS.items()}


def test_regional_analyst_sees_filtered_figures(figures):
    assert {"data_engineer", "regional_analyst"} <= set(figures), "the persona tests did not all pass"
    everything, own = figures["data_engineer"]["sales"], figures["regional_analyst"]["sales"]
    total, filtered = (f["Revenue"][0]["revenue"] for f in (everything, own))
    assert 0 < filtered < total, (filtered, total)
    by_country = {r["customer_country"]: r["revenue"] for r in own["Revenue by country"]}
    assert by_country and set(by_country) <= REGION, by_country
    full = {r["customer_country"]: r["revenue"] for r in everything["Revenue by country"]}
    assert set(full) - REGION, "the unfiltered chart has no other country, so the filter proves nothing"
    assert by_country == pytest.approx({c: full[c] for c in by_country})
    assert filtered == pytest.approx(sum(by_country.values()))


@pytest.mark.parametrize("persona", [p for p in VIEWERS if p != "regional_analyst"])
def test_unfiltered_personas_see_the_same_revenue(persona, figures):
    assert {"data_engineer", persona} <= set(figures), "the persona tests did not all pass"
    revenue = figures[persona]["sales"]["Revenue"][0]["revenue"]
    assert revenue == pytest.approx(figures["data_engineer"]["sales"]["Revenue"][0]["revenue"])


def sql_lab_execute(page):
    """A SQL Lab statement as the logged-in user, the request the editor itself sends."""
    token = api(page, "/api/v1/security/csrf_token/").json()["result"]
    database = api(page, "/api/v1/database/").json()["result"][0]["id"]
    return page.request.post(
        f"{SUPERSET}/api/v1/sqllab/execute/",
        headers={"X-CSRFToken": token, "Referer": SUPERSET},
        data={
            "database_id": database,
            "sql": "SELECT MEASURE(revenue) FROM fct_order_items",
            "runAsync": False,
            "client_id": uuid.uuid4().hex[:10],
        },
    )


def test_data_engineer_may_use_sql_lab(page):
    keycloak_login(page, "data_engineer")
    result = sql_lab_execute(page)
    assert result.status == 200 and result.json()["data"], result.text()[:300]


@pytest.mark.parametrize("persona", [p for p in VIEWERS if p != "data_engineer"])
def test_sql_lab_is_closed(persona, page):
    keycloak_login(page, persona)
    result = sql_lab_execute(page)
    assert result.status == 403, result.text()[:300]


def dashboard_slugs(page) -> set[str]:
    listed = api(page, "/api/v1/dashboard/")
    assert listed.ok, listed.status
    return {d["slug"] for d in listed.json()["result"]}


def audit_dataset_query(page):
    """A read of the audit dataset as the logged-in user, the request a chart sends; None without access to it."""
    found = api(page, "/api/v1/dataset/").json()["result"]
    ids = [d["id"] for d in found if d["table_name"] == "audit_events"]
    if not ids:
        return None
    token = api(page, "/api/v1/security/csrf_token/").json()["result"]
    return page.request.post(
        f"{SUPERSET}/api/v1/chart/data",
        headers={"X-CSRFToken": token, "Referer": SUPERSET},
        data={
            "datasource": {"id": ids[0], "type": "table"},
            "queries": [{"columns": ["user_name"], "metrics": [], "row_limit": 5}],
            "result_type": "full",
        },
    )


def authorize(page, url: str) -> None:
    """The authorization tab of the `trino_audit` database: Keycloak knows the user already and sends them back."""
    tab = page.context.new_page()
    with tab.expect_response(lambda r: "/api/v1/database/oauth2/" in r.url) as answer:
        tab.goto(url)
    assert answer.value.ok, answer.value.status


def read_audit(page):
    """`audit_dataset_query`, authorizing first if Superset asks: it does once per user, then keeps the token."""
    result = audit_dataset_query(page)
    if result is not None and not result.ok:
        error = result.json().get("errors", [{}])[0]  # Trino's refusal comes as `message` instead
        if error.get("error_type") == "OAUTH2_REDIRECT":
            authorize(page, error["extra"]["url"])  # the address behind the link a chart shows
            result = audit_dataset_query(page)
    return result


def test_auditor_sees_the_audit_dashboard_and_nothing_else(page):
    keycloak_login(page, "auditor")
    assert dashboard_slugs(page) == {"audit"}
    assert {d["table_name"] for d in api(page, "/api/v1/dataset/").json()["result"]} == {"audit_events"}
    for slug in DASHBOARDS:
        for path in (f"/api/v1/dashboard/{slug}", f"/api/v1/dashboard/{slug}/charts"):
            assert api(page, path).status in (401, 403, 404), path
    answer = read_audit(page)
    assert answer.ok and answer.json()["result"][0]["data"], answer.text()[:300]
    open_dashboard(page, "audit", AUDIT_CHARTS, may_be_empty=True)


@pytest.mark.parametrize("persona", VIEWERS)
def test_no_other_persona_gets_the_audit_log(persona, page):
    keycloak_login(page, persona)
    if persona != "data_engineer":  # Superset shows an Admin every dashboard; Trino still refuses the data
        assert "audit" not in dashboard_slugs(page)
        for path in ("/api/v1/dashboard/audit", "/api/v1/dashboard/audit/charts"):
            assert api(page, path).status in (403, 404), path
    result = read_audit(page)
    if result is None:  # no access to the database at all (Gamma)
        assert persona == "business_user"
        return
    assert not result.ok and "Access Denied" in result.text(), result.text()[:300]


def test_grafana_shows_the_four_dashboards_after_a_keycloak_login(page):
    grafana = f"http://localhost:{ENV.get('PORT_GRAFANA', '')}"
    try:
        page.request.get(f"{grafana}/api/health", timeout=5000)
    except Exception:  # noqa: BLE001 - the CI subset runs without obs
        pytest.skip("Grafana is not running (profile obs)")
    page.goto(f"{grafana}/login/generic_oauth")
    page.fill("#username", "data_engineer")
    page.fill("#password", ENV["KEYCLOAK_PERSONA_PASSWORD_DATA_ENGINEER"])
    page.click("#kc-login")
    page.wait_for_url(re.compile(re.escape(grafana) + r"/(?!login).*"))
    found = page.request.get(f"{grafana}/api/search?type=dash-db")
    assert found.ok, found.status
    assert {d["uid"] for d in found.json()} >= {"containers", "query-engines", "dagster-health", "storage-catalog"}
