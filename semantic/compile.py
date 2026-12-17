"""Compile Cube measures to plain SQL so metric definitions can be checked on DuckDB without a Cube server.

Covers only what the models in semantic/model/cubes use: count, sum, count_distinct, number, measure filters and
dimensions on one cube. The real engine is Cube; this is the parity oracle for the definitions.
"""

import re
from pathlib import Path

import yaml

CUBES_DIR = Path(__file__).resolve().parent / "model" / "cubes"
ALIAS = "t"


def load_cubes(directory: Path = CUBES_DIR) -> dict[str, dict]:
    cubes: dict[str, dict] = {}
    for path in sorted(directory.glob("*.yml")):
        for cube in yaml.safe_load(path.read_text())["cubes"]:
            cubes[cube["name"]] = cube
    return cubes


def _measure_sql(cube: dict, name: str) -> str:
    m = next(x for x in cube["measures"] if x["name"] == name)
    kind, sql = m["type"], m.get("sql")
    if kind == "number":
        return re.sub(r"\{(\w+)\}", lambda r: f"({_measure_sql(cube, r.group(1))})", sql)
    agg = {"count": "count(*)", "sum": f"sum({sql})", "count_distinct": f"count(distinct {sql})"}[kind]
    where = " and ".join(f["sql"].replace("{CUBE}", ALIAS) for f in m.get("filters", []))
    return f"{agg} filter (where {where})" if where else agg


def query(cube: dict, measures: list[str], dimensions: list[str] = (), where: str = "") -> str:
    """SQL for one cube. `where` stands for the persona row filter Trino applies under the cube."""
    source = f"({cube['sql']})" if "sql" in cube else cube["sql_table"]
    dims = [f"{ALIAS}.{next(d for d in cube['dimensions'] if d['name'] == n)['sql']} as {n}" for n in dimensions]
    cols = dims + [f"{_measure_sql(cube, n)} as {n}" for n in measures]
    sql = f"select {', '.join(cols)} from {source} as {ALIAS}"
    if where:
        sql += f" where {where}"
    if dims:
        sql += f" group by {', '.join(str(i + 1) for i in range(len(dims)))} order by 1"
    return sql
