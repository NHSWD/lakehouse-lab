# `ingestion/`

One seed feeds every source (ADR-0005).

| Module | Provides |
|---|---|
| `orders.py` | `orders` and `order_items` batch files (CSV) with injected duplicates and invalid rows |
| `shop.py` | `customers` and `products`, their simulated-day changes and invalid records |
| `shop_api.py` | mock REST API over `shop.py`: `python -m ingestion.shop_api` |
| `shop_dlt.py` | dlt pipeline: shop API -> Parquet in landing (`shop/<entity>/dt=`), incremental on `updated_at`, plus the manifests of `customers` and `products` |
| `clickstream.py` | deterministic click events into Redpanda topic `clickstream`: `python -m ingestion.clickstream` |
| `landing.py` | the immutable landing bucket: sinks, cumulative manifests, verification |

Defaults: 10,000 history orders (about 30,000 items) over 30 days from 2026-01-01, 2,000 customers, 500 products. The
scale knob (`--orders`) changes orders and items only.

## Batch files
`python -m ingestion [--orders N] [--seed S] [--day N] [--out DIR]`; the columns are listed in `orders.py`. Day 0 is the
history; `--day N` also lands simulated days 1..N, one date each with about `orders / 30` orders.

## Landing is immutable
A run only adds files and extends `_manifests/<entity>/manifest.json`. Running the same input again writes nothing, and a
lower `--day` removes nothing. Other settings (seed, orders, start date, days) on a used bucket, or a file whose content
differs, fail the run before anything is written.

**Reset (the way to correct or rescale data):** `make reset CONFIRM=yes`, which **deletes all stack data** and `.env`,
then load again (`make demo-m2`, or `make up PROFILES=etl` and the Dagster job). A stack loaded by M1 needs this once.

## Shop API
`GET /customers` and `/products` with `page`, `page_size` (default 100, max 1000), `updated_since` (inclusive) and
`as_of_day`; the response is `{data, page, page_size, total, total_pages}`. Every 10th request is refused with `429` and
`Retry-After: 1`. Details are in `shop_api.py`. It keeps no data state and uses the standard library only.

It binds `127.0.0.1:8000`; a container passes `--host 0.0.0.0` and publishes no host port. If the order files are
generated with another seed, start date or number of days, start the API with the same values (`--seed` or `SHOP_SEED`,
`--start-date`, `--history-days`).

PII columns (`shop.PII_COLUMNS`: name, email, phone, address) are fake and are tagged in dbt for M3 masking.

## Clickstream producer
A one-shot Job of the `etl` chart that `make up` never starts (`enabled: false`, 64 MiB, the budget guard counts it as 0 and ADR-0005 s8
reserves it by hand). It creates the topic `clickstream` with 3 partitions if missing (so a consumer cannot create it with the
wrong count), sends the events keyed by `session_id`, waits for every acknowledgement and exits non-zero if one fails.
It logs in as `kafka` with `REDPANDA_PASSWORD` (ADR-0013). Run it from the repo root with the stack up:

```sh
kubectl --context minikube -n lakehouse-etl exec deploy/dagster-daemon -- \
  python -m ingestion.clickstream [--events N] [--seed S]
```

Default 100,000 events, seed 42 (`CLICKSTREAM_EVENTS` overrides the default); `event_id` is `E` + the 1-based position, so the
same call always produces the same events, and a second call duplicates them (allowed: silver removes duplicates). Bronze
holds the raw JSON, `bronze.clickstream` is filled by the Dagster asset `bronze_clickstream` (`spark/README.md`).
