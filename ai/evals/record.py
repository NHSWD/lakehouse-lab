"""Build `recordings.json`: the reference rows of every golden case, from its SQL on a small DuckDB gold fixture.

`python -m ai.evals.record` rewrites the file; a unit test fails when it is stale. Replay (CI) uses these rows as
both the reference and the Cube answer, so it proves the harness, the recorded Cube queries against /meta and the
reference SQL syntax. Real execution accuracy needs `make eval-ai` against Ollama and the live gold tables.
"""

from __future__ import annotations

import json

import duckdb

from ai.evals.harness import RECORDINGS, load_cases, norm


def fixture() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect()
    c.execute("create schema gold")
    c.execute(
        "create table gold.fct_order_items as select * from (values "
        "('i1','o1','delivered','Springfield',20190101,'p1',2,10.00),"
        "('i2','o1','delivered','Springfield',20190101,'p2',1,5.00),"
        "('i3','o2','cancelled','Springfield',20190101,'p1',4,40.00),"
        "('i4','o3','shipped','Elsewhere',20190102,'p2',3,30.00),"
        "('i5','o4','delivered','Riverton',20190105,'p3',1,7.50),"
        "('i6','o5','cancelled','Riverton',20200106,'p3',2,15.00),"
        "('i7','o6','delivered','Fairview',20200107,'p1',5,50.00)"
        ") t(order_item_id,order_id,status,customer_country,date_key,product_key,quantity,line_amount)"
    )
    c.execute(
        "create table gold.fct_page_views as select * from (values "
        "('e1','s1','Springfield',20190101),('e2','s1','Springfield',20190101),('e3','s2',null,20190101),"
        "('e4','s3','Elsewhere',20190102),('e5','s4','Riverton',20190105),('e6','s5','Fairview',20200107)"
        ") t(event_id,session_id,customer_country,date_key)"
    )
    c.execute(
        "create table gold.dim_product as select * from (values ('p1','Desk','Furniture',99.0),"
        "('p2','Lamp','Lighting',20.0),('p3','Chair','Furniture',45.0)) t(product_key,name,category,price)"
    )
    c.execute(
        "create table gold.dim_date as select * from (values (20190101,DATE '2019-01-01',2019,1,false),"
        "(20190102,DATE '2019-01-02',2019,1,false),(20190105,DATE '2019-01-05',2019,1,true),"
        "(20200106,DATE '2020-01-06',2020,1,false),(20200107,DATE '2020-01-07',2020,1,false)"
        ") t(date_key,date_day,year,month,is_weekend)"
    )
    return c


def build() -> dict[str, list[list]]:
    con = fixture()
    out = {}
    for case in load_cases():
        if "sql" in case:
            rows = [[norm(v) for v in row] for row in con.execute(case["sql"]).fetchall()]
            out[case["id"]] = sorted(rows, key=repr)  # stable file; the scoring ignores row order
    return out


def main() -> None:
    RECORDINGS.write_text(json.dumps(build(), indent=1, sort_keys=True, default=str) + "\n")


if __name__ == "__main__":
    main()
