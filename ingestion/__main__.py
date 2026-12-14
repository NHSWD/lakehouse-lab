"""CLI: python -m ingestion [--orders N] [--seed S] [--day N] [--out DIR].

Lands `orders` and `order_items` (customers and products come from the shop API, ingestion/shop_api.py).
Without --out, writes to S3 and needs S3_BUCKET_LANDING, S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY and S3_SECRET_KEY
(no defaults; see .env.example). With --out, writes to that directory and needs none of them.
Landing is immutable: a rerun adds only what is missing; other settings on a used bucket fail (ingestion/landing.py).
"""

import argparse
from datetime import date
from pathlib import Path

from ingestion.landing import LocalSink, S3Sink
from ingestion.orders import DEFAULT_DAYS, DEFAULT_ORDERS, DEFAULT_START_DATE, MAX_ORDERS, Config, write_orders


def main() -> None:
    p = argparse.ArgumentParser(description="Generate synthetic orders into the landing bucket.")
    p.add_argument("--seed", type=int, default=Config.seed)
    p.add_argument("--orders", type=int, default=DEFAULT_ORDERS, help=f"valid history orders, 1..{MAX_ORDERS}")
    p.add_argument("--start-date", type=date.fromisoformat, default=DEFAULT_START_DATE)
    p.add_argument("--days", type=int, default=DEFAULT_DAYS, help="length of the history")
    p.add_argument("--day", type=int, default=0, help="simulated day to land up to (0 = history only)")
    p.add_argument("--out", type=Path, help="write to this local directory instead of S3")
    a = p.parse_args()
    try:
        cfg = Config(seed=a.seed, orders=a.orders, start_date=a.start_date, days=a.days, day=a.day)
        manifests = write_orders(cfg, LocalSink(a.out) if a.out else S3Sink())
    except (ValueError, RuntimeError) as e:
        raise SystemExit(f"error: {e}") from e
    for entity, man in manifests.items():
        print(
            f"{entity}: day={man['day']} rows_written={man['rows_written']} "
            f"duplicates_injected={man['duplicates_injected']} invalid_injected={man['invalid_injected']} "
            f"files={len(man['files'])}"
        )


if __name__ == "__main__":
    main()
