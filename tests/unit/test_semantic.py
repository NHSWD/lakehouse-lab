"""Semantic layer (ADR-0007, issue #181): model lint and metric parity on DuckDB fixtures. No Docker needed."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import duckdb
import pytest

from semantic import compile as sc

ROOT = Path(__file__).resolve().parents[2]
CUBES = sc.load_cubes()
GOLD = {m for m in re.findall(r"(?m)^  - name: (\w+)$", (ROOT / "transform/models/gold/schema.yml").read_text())}
METRICS = ["revenue", "orders", "aov", "units", "page_views", "conversion"]


def test_model_lint_every_cube_and_measure_is_governed():
    assert set(CUBES) >= {"fct_order_items", "fct_page_views", "dim_product", "dim_date", "funnel"}
    for name, cube in CUBES.items():
        assert cube.get("description") and cube["meta"]["owner"], name
        if "sql_table" in cube:  # ADR-0007 s1: cube names equal gold table names
            assert cube["sql_table"] == f"gold.{name}" and name in GOLD, name
        for m in cube.get("measures", []):
            assert m.get("description") and m["meta"].get("owner"), f"{name}.{m['name']}"
        for ref in re.findall(r"\{(\w+)\}", " ".join(j["sql"] for j in cube.get("joins", []))):
            assert ref == "CUBE" or ref in CUBES, f"{name} joins unknown cube {ref}"


def test_every_governed_metric_is_defined_once():
    owners = {m["name"] for c in CUBES.values() for m in c.get("measures", [])}
    assert set(METRICS) <= owners
    definitions: dict[str, set] = {}
    for cube in CUBES.values():
        for m in cube.get("measures", []):
            filters = tuple(f["sql"] for f in m.get("filters", []))
            definitions.setdefault(m["name"], set()).add((m["type"], m.get("sql"), filters))
    assert not {name for name, found in definitions.items() if len(found) > 1}


def test_cube_columns_exist_in_gold_contract():
    schema = (ROOT / "transform/models/gold/schema.yml").read_text()
    for name, cube in CUBES.items():
        if "sql_table" not in cube:
            continue
        block = re.split(r"(?m)^  - name: ", schema)
        cols = set(re.findall(r"(?m)^      - name: (\w+)$", next(b for b in block if b.startswith(name + "\n"))))
        for d in cube["dimensions"]:
            assert d["sql"] in cols, f"{name}.{d['name']}"


def test_cube_config_is_the_mounted_one_and_rejects_unknown_personas():
    js = (ROOT / "deploy/compose/cube/cube.js").read_text()
    assert "checkSqlAuth" in js and "unknown persona" in js and "securityContext: { user }" in js
    assert not list((ROOT / "semantic").rglob("*.js"))  # semantic/ is Cube's model directory


# Runs cube.js under node with the Trino driver and the token endpoint stubbed.
DRIVER_FACTORY_JS = """
const Module = require("module");
const load = Module._load;
Module._load = (name, ...rest) =>
  name === "@cubejs-backend/prestodb-driver"
    ? { PrestoDriver: class { constructor(c) { this.user = c.user; this.select = c.useSelectTestConnection; } } }
    : load(name, ...rest);
global.fetch = async () => ({ ok: true, json: async () => ({ access_token: "t", expires_in: 900 }) });
const config = require(process.argv[1]);
(async () => {
  const out = [];
  for (const context of JSON.parse(process.argv[2])) {
    try {
      const driver = await config.driverFactory({ securityContext: context });
      out.push(driver.select ? driver.user : "tests the connection with /v1/node");
    } catch (e) {
      out.push(e.message);
    }
  }
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")
def test_driver_factory_refuses_unknown_personas_but_allows_no_persona():
    contexts = [{"user": "analyst"}, {"user": "admin"}, {"user": ""}, {"user": "service-account-svc-cube"}, {}, None]
    done = subprocess.run(
        ["node", "-e", DRIVER_FACTORY_JS, str(ROOT / "deploy/compose/cube/cube.js"), json.dumps(contexts)],
        env={**os.environ, "CUBE_SQL_PERSONAS": "analyst,auditor"},
        capture_output=True,
        text=True,
        check=True,
    )
    assert json.loads(done.stdout) == [
        "analyst",
        "unknown persona: admin",
        "unknown persona: ",
        "unknown persona: service-account-svc-cube",
        "service-account-svc-cube",
        "service-account-svc-cube",
    ]


# --- parity on DuckDB fixtures -------------------------------------------------------------------------------

COUNTRIES = ("Springfield", "Riverton", "Fairview", "Lakeside")


@pytest.fixture
def con():
    c = duckdb.connect()
    c.execute("create schema gold")
    c.execute(
        "create table gold.fct_order_items as select * from (values "
        "('i1','o1','delivered','Springfield',20190101,2,10.00),"
        "('i2','o1','delivered','Springfield',20190101,1,5.00),"
        "('i3','o2','cancelled','Springfield',20190101,4,40.00),"
        "('i4','o3','shipped','Elsewhere',20190102,3,30.00),"
        "('i5','o4','delivered','Riverton',20190102,1,7.50)"
        ") t(order_item_id,order_id,status,customer_country,date_key,quantity,line_amount)"
    )
    c.execute(
        "create table gold.fct_page_views as select * from (values "
        "('e1','s1','Springfield',20190101),('e2','s1','Springfield',20190101),('e3','s2',null,20190101),"
        "('e4','s3','Elsewhere',20190102),('e5','s4','Riverton',20190102)"
        ") t(event_id,session_id,customer_country,date_key)"
    )
    return c


def run(con, cube, measures, dims=(), where=""):
    return con.execute(sc.query(CUBES[cube], measures, list(dims), where)).fetchall()


def test_revenue_orders_aov_units_match_hand_written_sql(con):
    got = run(con, "fct_order_items", ["revenue", "orders", "completed_orders", "aov", "units"])[0]
    ref = con.execute(
        "select sum(line_amount) filter (where status<>'cancelled'), count(distinct order_id), "
        "count(distinct order_id) filter (where status<>'cancelled'), "
        "sum(line_amount) filter (where status<>'cancelled') / 3, sum(quantity) filter (where status<>'cancelled') "
        "from gold.fct_order_items"
    ).fetchone()
    assert [float(x) for x in got] == [float(x) for x in ref] == [52.5, 4, 3, 17.5, 7]


def test_revenue_and_orders_match_the_daily_revenue_model(con):
    """gold.daily_revenue: order_count over all statuses, revenue excludes cancelled."""
    con.execute(
        "create table orders as select order_id, date_key, status, sum(line_amount) as amount "
        "from gold.fct_order_items group by all"
    )
    ref = con.execute(
        "select date_key, count(*), coalesce(sum(amount) filter (where status<>'cancelled'),0) from orders "
        "group by 1 order by 1"
    ).fetchall()
    cube = dict(CUBES["fct_order_items"], dimensions=[{"name": "date_key", "sql": "date_key"}])
    got = con.execute(sc.query(cube, ["orders", "revenue"], ["date_key"])).fetchall()
    assert [(d, int(o), float(r)) for d, o, r in got] == [(d, int(o), float(r)) for d, o, r in ref]


def test_page_views_and_conversion(con):
    assert run(con, "fct_page_views", ["page_views", "sessions"]) == [(5, 4)]
    (conv,) = run(con, "funnel", ["conversion"])[0]
    assert float(conv) == pytest.approx(3 / 4)


def test_regional_analyst_sees_only_their_countries_in_every_metric(con):
    """The Trino row filter sits on the facts (ADR-0007 s3), so no metric leaks other countries (no NULL row either)."""
    flt = "customer_country IN ({})".format(", ".join(f"'{c}'" for c in COUNTRIES))
    rules = json.loads((ROOT / "deploy/compose/trino/rules.json").read_text())
    mine = [t for t in rules["tables"] if t.get("user") == "regional_analyst"]
    facts = [t for t in mine if t.get("table", "").startswith("fct_")]
    assert facts and all(t["filter"].startswith("customer_country IN") for t in facts)  # rules and test agree
    rev = run(con, "fct_order_items", ["revenue", "orders"], where=flt)[0]
    assert (float(rev[0]), rev[1]) == (22.5, 3)  # Springfield + Riverton, cancelled excluded from revenue
    by_country = run(con, "fct_order_items", ["revenue"], ["customer_country"], where=flt)
    assert {c for c, _ in by_country} <= set(COUNTRIES)
    assert run(con, "fct_page_views", ["page_views"], where=flt) == [(3,)]
    # funnel: anonymous sessions (null country) drop out for the regional persona, like Trino's filter
    (conv,) = run(con, "funnel", ["conversion"], where=flt)[0]
    assert float(conv) == pytest.approx(2 / 2)
