"""Seeded, deterministic `orders` and `order_items` batch generator for the landing bucket (ADR-0005 s1, s2).

Format: CSV (stdlib `csv`, no pyarrow). Why CSV and not Parquet: injected invalid rows must be able to violate the
schema (unparsable timestamp, empty customer id, negative amount), which a typed Parquet column cannot hold. Spark
reads every column as a string and bronze keeps them raw (ADR-0003).

Schema (fixed, header row always present, column order stable):
    orders
        order_id     str   "O" + 10 digits, unique among valid rows
        customer_id  str   a customer of ingestion/shop.py; empty in `null_customer` invalid rows
        order_ts     str   ISO-8601 UTC "YYYY-MM-DDTHH:MM:SSZ"; garbage in `bad_timestamp` invalid rows
        status       str   one of STATUSES; "unknown" in `bad_status` invalid rows
        amount       str   2 places, sum of quantity * unit_price of its items; negative in `negative_amount` rows
    order_items
        order_item_id  str  "I" + order number + "-" + line, unique among valid rows
        order_id       str  a valid order
        product_id     str  a product of ingestion/shop.py; empty in `null_product` invalid rows
        quantity       str  integer >= 1; "0" in `bad_quantity` invalid rows
        unit_price     str  2 places, the product price on the order's simulated day; negative in `negative_price` rows

Simulated days: day 0 is the history (`orders` valid orders over `days` dates), each day N >= 1 adds one date with
about orders/days orders. A run of day N lands days 0..N; files already landed are left alone (landing.commit).

Layout: s3://<bucket>/<entity>/dt=YYYY-MM-DD/<entity>-NNNNN.csv, dt = the order date (for `bad_timestamp` rows, the
date they were assigned to). Manifest: s3://<bucket>/_manifests/<entity>/manifest.json.

Reconciliation contract, per entity: landing rows = rows_written; bronze = rows_written; silver = rows_written -
duplicates_injected - invalid_injected (= valid_rows). Duplicates are exact copies of a valid row in the same partition;
invalid rows have their own unique ids, so the two sets never overlap.
"""

from __future__ import annotations

import csv
import io
import random
from collections import defaultdict
from dataclasses import dataclass
from datetime import date

from ingestion import landing, shop

SOURCE = "orders"
ITEMS = "order_items"
COLUMNS = ("order_id", "customer_id", "order_ts", "status", "amount")
ITEM_COLUMNS = ("order_item_id", "order_id", "product_id", "quantity", "unit_price")
ENTITY_COLUMNS = {SOURCE: COLUMNS, ITEMS: ITEM_COLUMNS}
STATUSES = ("placed", "paid", "shipped", "delivered", "cancelled")
INVALID_KINDS = ("null_customer", "bad_timestamp", "bad_status", "negative_amount")
ITEM_INVALID_KINDS = ("null_product", "bad_quantity", "negative_price")
MANIFEST_KEY = landing.manifest_key(SOURCE)
DEFAULT_ORDERS = 10_000
MAX_ORDERS = 1_000_000
DEFAULT_START_DATE = shop.DEFAULT_START_DATE
DEFAULT_DAYS = shop.DEFAULT_HISTORY_DAYS
ROWS_PER_FILE = 50_000
MAX_ITEMS = 5  # per order, uniform from 1: about 3 on average
MAX_QUANTITY = 3
INVALID_ORDER_BASE = 9_000_000_000  # invalid orders are numbered above every valid one


@dataclass(frozen=True)
class Config:
    seed: int = shop.DEFAULT_SEED
    orders: int = DEFAULT_ORDERS  # valid, distinct history orders; duplicates and invalid rows come on top
    duplicate_rate: float = 0.02
    invalid_rate: float = 0.01
    start_date: date = DEFAULT_START_DATE
    days: int = DEFAULT_DAYS
    rows_per_file: int = ROWS_PER_FILE
    day: int = 0  # simulated day to land up to

    def __post_init__(self) -> None:
        if not 1 <= self.orders <= MAX_ORDERS:
            raise ValueError(f"orders must be in 1..{MAX_ORDERS}")
        if not (0 <= self.duplicate_rate <= 1 and 0 <= self.invalid_rate <= 1):
            raise ValueError("rates must be in 0..1")
        if self.days < 1 or self.rows_per_file < 1:
            raise ValueError("days and rows_per_file must be >= 1")
        if not 0 <= self.day <= shop.MAX_DAY:
            raise ValueError(f"day must be in 0..{shop.MAX_DAY}")

    def fixed(self) -> dict:
        """What every run on one landing bucket must share; `day` is the only thing that may change."""
        return {
            "seed": self.seed,
            "orders": self.orders,
            "duplicate_rate": self.duplicate_rate,
            "invalid_rate": self.invalid_rate,
            "start_date": self.start_date.isoformat(),
            "days": self.days,
            "rows_per_file": self.rows_per_file,
        }


def _money(cents: int) -> str:
    return f"{cents // 100}.{cents % 100:02d}"


def _break_order(rng: random.Random, row: list[str]) -> str:
    kind = rng.choice(INVALID_KINDS)
    if kind == "null_customer":
        row[1] = ""
    elif kind == "bad_timestamp":
        row[2] = "not-a-timestamp"
    elif kind == "bad_status":
        row[3] = "unknown"
    else:
        row[4] = f"-{row[4]}"
    return kind


def _break_item(rng: random.Random, row: list[str]) -> str:
    kind = rng.choice(ITEM_INVALID_KINDS)
    if kind == "null_product":
        row[2] = ""
    elif kind == "bad_quantity":
        row[3] = "0"
    else:
        row[4] = f"-{row[4]}"
    return kind


def _order(rng: random.Random, number: int, day: date, prices: list[int]) -> tuple[list[str], list[list[str]]]:
    """One valid order and its items; the amount is the sum of the items."""
    order_id = f"O{number:010d}"
    ts = f"{day.isoformat()}T{rng.randrange(24):02d}:{rng.randrange(60):02d}:{rng.randrange(60):02d}Z"
    customer = f"C{rng.randrange(1, shop.CUSTOMERS + 1):06d}"
    status = rng.choice(STATUSES)
    items, total = [], 0
    for line in range(1, rng.randrange(MAX_ITEMS) + 2):
        product = rng.randrange(len(prices))
        quantity = rng.randrange(MAX_QUANTITY) + 1
        total += quantity * prices[product]
        items.append(
            [f"I{number:010d}-{line}", order_id, f"P{product + 1:04d}", str(quantity), _money(prices[product])]
        )
    return [order_id, customer, ts, status, _money(total)], items


class Batch:
    """The files and counts of one entity, collected partition by partition."""

    def __init__(self, entity: str, kinds: tuple[str, ...]) -> None:
        self.entity = entity
        self.files: list[landing.DataFile] = []
        self.valid = self.duplicates = 0
        self.invalid = dict.fromkeys(kinds, 0)

    def add(self, cfg: Config, day: date, rows: list[list[str]]) -> None:
        for n, start in enumerate(range(0, len(rows), cfg.rows_per_file)):
            chunk = rows[start : start + cfg.rows_per_file]
            buf = io.StringIO(newline="")
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(ENTITY_COLUMNS[self.entity])
            w.writerows(chunk)
            key = f"{self.entity}/dt={day.isoformat()}/{self.entity}-{n:05d}.csv"
            self.files.append(landing.DataFile(key, len(chunk), buf.getvalue().encode()))

    def header(self, cfg: Config, day: int) -> dict:
        return {
            "source": self.entity,
            "seed": cfg.seed,
            "columns": list(ENTITY_COLUMNS[self.entity]),
            "config": cfg.fixed(),
            "day": day,
            "valid_rows": self.valid,
            "duplicates_injected": self.duplicates,
            "invalid_injected": sum(self.invalid.values()),
            "invalid_by_kind": self.invalid,
        }


def _generate_day(cfg: Config, day: int, orders: Batch, items: Batch) -> None:
    """Add the rows of one simulated day; a pure function of the fixed config and `day`."""
    shop_cfg = shop.ShopConfig(seed=cfg.seed, start_date=cfg.start_date, history_days=cfg.days)
    rng = random.Random(f"{cfg.seed}:day:{day}")
    daily = max(1, round(cfg.orders / cfg.days))
    if day == 0:
        dates = [date.fromordinal(cfg.start_date.toordinal() + i) for i in range(cfg.days)]
        first, count, first_bad = 1, cfg.orders, 1
    else:
        dates = [shop.day_date(shop_cfg, day)]
        first, count = cfg.orders + 1 + (day - 1) * daily, daily
        first_bad = 1 + round(cfg.orders * cfg.invalid_rate) + (day - 1) * round(daily * cfg.invalid_rate)

    # which partition gets which order, duplicate and invalid row
    numbers: defaultdict[date, list[int]] = defaultdict(list)
    date_of = []
    for number in range(first, first + count):
        d = dates[rng.randrange(len(dates))]
        numbers[d].append(number)
        date_of.append(d)
    duplicated: defaultdict[date, list[int]] = defaultdict(list)
    for _ in range(round(count * cfg.duplicate_rate)):
        i = rng.randrange(count)
        duplicated[date_of[i]].append(first + i)
    broken: defaultdict[date, list[int]] = defaultdict(list)
    for k in range(round(count * cfg.invalid_rate)):
        broken[dates[rng.randrange(len(dates))]].append(INVALID_ORDER_BASE + first_bad + k)

    prices = shop.price_cents(shop_cfg, day)
    for d in dates:
        part = random.Random(f"{cfg.seed}:orders:{d.isoformat()}")
        order_rows, item_rows, lines = {}, [], {}
        for number in numbers[d]:
            order_rows[number], own = _order(part, number, d, prices)
            item_rows += own
            lines[number] = len(own)
        rows = list(order_rows.values())
        rows += [list(order_rows[n]) for n in duplicated[d]]
        for number in broken[d]:
            row, _ = _order(part, number, d, prices)  # its items are not landed
            orders.invalid[_break_order(part, row)] += 1
            rows.append(row)
        orders.valid += len(order_rows)
        orders.duplicates += len(duplicated[d])

        item_dups = [list(item_rows[part.randrange(len(item_rows))]) for _ in _share(item_rows, cfg.duplicate_rate)]
        item_bad = []
        for _ in _share(item_rows, cfg.invalid_rate):  # a further line of a valid order, one defect
            number = numbers[d][part.randrange(len(numbers[d]))]
            lines[number] += 1
            product = part.randrange(len(prices))
            row = [
                f"I{number:010d}-{lines[number]}",
                f"O{number:010d}",
                f"P{product + 1:04d}",
                str(part.randrange(MAX_QUANTITY) + 1),
                _money(prices[product]),
            ]
            items.invalid[_break_item(part, row)] += 1
            item_bad.append(row)
        items.valid += len(item_rows)
        items.duplicates += len(item_dups)
        item_rows += item_dups + item_bad

        part.shuffle(rows)  # interleave duplicates and invalid rows with valid ones
        part.shuffle(item_rows)
        orders.add(cfg, d, rows)
        items.add(cfg, d, item_rows)


def _share(rows: list, rate: float) -> range:
    return range(round(len(rows) * rate))


def generate(cfg: Config, day: int | None = None) -> tuple[Batch, Batch]:
    """Pure: the `orders` and `order_items` files and counts of days 0..`day` (default cfg.day). No clock, no I/O."""
    orders, items = Batch(SOURCE, INVALID_KINDS), Batch(ITEMS, ITEM_INVALID_KINDS)
    for n in range((cfg.day if day is None else day) + 1):
        _generate_day(cfg, n, orders, items)
    return orders, items


def write_orders(cfg: Config, sink: landing.Sink) -> dict[str, dict]:
    """Land the files up to `cfg.day` that are not there yet; returns the manifests of `orders` and `order_items`.

    Never goes back: if the bucket already holds a later day, the manifests stay at that day.
    """
    sink.check()
    day = cfg.day
    for entity in ENTITY_COLUMNS:
        man = landing.read_manifest(sink, entity)
        if man is None:
            continue
        if man.get("config") != cfg.fixed():
            raise ValueError(
                f"landing already holds {entity} generated with {man.get('config', 'the M1 generator')}, "
                f"not {cfg.fixed()}: {landing.RESET_HINT}"
            )
        day = max(day, man["day"])
    return landing.commit(sink, {b.entity: (b.header(cfg, day), b.files) for b in generate(cfg, day)})
