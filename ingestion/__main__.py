"""CLI: python -m ingestion [--orders N] [--seed S] [--out DIR]. Without --out, writes to S3 (env S3_*)."""

import argparse
from datetime import date
from pathlib import Path

from ingestion.orders import DEFAULT_ORDERS, DEFAULT_START_DATE, MAX_ORDERS, Config, LocalSink, S3Sink, write_orders


def main() -> None:
    p = argparse.ArgumentParser(description="Generate synthetic orders into the landing bucket.")
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--orders", type=int, default=DEFAULT_ORDERS, help=f"valid orders, 1..{MAX_ORDERS}")
    p.add_argument("--start-date", type=date.fromisoformat, default=DEFAULT_START_DATE)
    p.add_argument("--days", type=int, default=30)
    p.add_argument("--out", type=Path, help="write to this local directory instead of S3")
    a = p.parse_args()
    cfg = Config(seed=a.seed, orders=a.orders, start_date=a.start_date, days=a.days)
    man = write_orders(cfg, LocalSink(a.out) if a.out else S3Sink())
    print(
        f"rows_written={man.rows_written} duplicates_injected={man.duplicates_injected} "
        f"invalid_injected={man.invalid_injected} files={len(man.files)}"
    )


if __name__ == "__main__":
    main()
