# `orchestration/`

Dagster code location with the M1 asset graph (ADR-0003 s6). Materialization is manual; there are no schedules or sensors.

| Asset | Runs | Does |
|---|---|---|
| `generated_orders` | `ingestion/` | adds the synthetic orders and order items to the immutable landing bucket (`ingestion/README.md`) |
| `landing_files` | `ingestion/` | checks the landed files against the manifests |
| `bronze_orders` | `spark/bronze.py` | loads them into Iceberg `bronze.orders` through Spark Connect |
| `bronze_order_items` | `spark/bronze.py` | the same loader, into `bronze.order_items` |
| `silver/orders`, `gold/daily_revenue`, `gold/orders_by_status` | `transform/` (`dbt build`) | dbt tests appear as asset checks |

## Run
`make up PROFILES=etl`, open the Dagster UI at http://127.0.0.1:3010 and choose **Materialize all** (or launch the job
`orders_pipeline`). From the command line:

```sh
COMPOSE_ENV_FILES="$PWD/.env" docker compose -f deploy/compose/docker-compose.yml --profile core --profile etl \
  exec -T dagster-daemon dagster job launch -w /opt/dagster/home/workspace.yaml -j orders_pipeline
```

The scale knob is run config of `generated_orders` (default 10000, at most 1000000), for example in the UI launchpad:

```yaml
ops:
  generated_orders:
    config:
      orders: 1000000
```

`day` (default 0) lands the simulated days up to that one. Changing `orders`, `seed`, `days` or `start_date` on a loaded
stack needs a reset (`ingestion/README.md`).

The code is baked into the image, so run `make up PROFILES=etl` again after changing `ingestion/`, `orchestration/`,
`spark/` or `transform/`. The graph is checked by `make smoke-etl`.
