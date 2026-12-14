"""Seeded `customers` and `products`: the data behind the shop API and the foreign keys of the order files.

Pure and stdlib only, so the shop API container needs no packages. All PII is fake (example.com, 555-01xx numbers).

Simulated days (ADR-0005 s2): day 0 is the initial state, `updated_at` = the history start date. Day N >= 1 is dated
start_date + history_days - 1 + N and changes a few addresses, emails and prices, as a pure function of (seed, N).

Records:
    customers  customer_id "C" + 6 digits, name, email, phone, address (PII_COLUMNS), updated_at
    products   product_id "P" + 4 digits, name, category, price (number, 2 places, > 0), updated_at

A few invalid records (INVALID_KINDS) exist from day 0. They have their own ids, above the valid range, so no order
references them; silver has to drop them.
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from functools import lru_cache

# tagged for M3 masking; dbt carries this on as `meta: {pii: true}` (ADR-0005 s5)
PII_COLUMNS = ("name", "email", "phone", "address")
CUSTOMERS = 2_000
PRODUCTS = 500
MAX_DAY = 3_650
DEFAULT_SEED = 42
DEFAULT_START_DATE = date(2026, 1, 1)
DEFAULT_HISTORY_DAYS = 30
INVALID_KINDS = {"customers": ("null_name", "null_email", "bad_email"), "products": ("null_name", "negative_price")}
INVALID_RATE = 0.01
ADDRESS_CHANGE_RATE = EMAIL_CHANGE_RATE = 0.01
PRICE_CHANGE_RATE = 0.02

_FIRST = "Ada Ben Cora Dan Eli Fay Gus Hana Ivan Jo Kai Lena Milo Nora Omar Pia Quin Rosa Sven Tara".split()
_LAST = "Alder Birch Cedar Dahl Elm Frost Gale Hart Iverson Juniper Kline Lowe Moss Nash Oakes Pike Reed Stone".split()
_STREETS = "Maple Oak Pine Harbor Meadow River Hill Lake Garden Mill".split()
_CITIES = "Springfield Riverton Fairview Lakeside Greenville Ashford Milton Clayton".split()
_ADJECTIVES = "Compact Classic Smart Sturdy Light Bright Quiet Rapid".split()
_CATEGORIES = {
    "kitchen": ("Kettle", "Pan", "Mug"),
    "office": ("Lamp", "Notebook", "Chair"),
    "outdoor": ("Tent", "Bottle", "Backpack"),
    "audio": ("Speaker", "Headset", "Radio"),
}


@dataclass(frozen=True)
class ShopConfig:
    seed: int = DEFAULT_SEED
    start_date: date = DEFAULT_START_DATE
    history_days: int = DEFAULT_HISTORY_DAYS


def day_date(cfg: ShopConfig, day: int) -> date:
    """The calendar date of simulated day `day` >= 1; day 0 is the history before it."""
    return cfg.start_date + timedelta(days=cfg.history_days - 1 + day)


def timestamp(day: date) -> str:
    return f"{day.isoformat()}T00:00:00Z"


def _count(total: int, rate: float) -> int:
    return max(1, round(total * rate))


def _address(rng: random.Random) -> str:
    return f"{rng.randrange(1, 1000)} {rng.choice(_STREETS)} Street, {rng.choice(_CITIES)} {rng.randrange(10_000):05d}"


def _customer(cfg: ShopConfig, n: int) -> dict:
    rng = random.Random(f"{cfg.seed}:customer:{n}")
    first, last = rng.choice(_FIRST), rng.choice(_LAST)
    return {
        "customer_id": f"C{n:06d}",
        "name": f"{first} {last}",
        "email": f"{first}.{last}.{n}@example.com".lower(),
        "phone": f"+1-{rng.randrange(200, 1000)}-555-01{rng.randrange(100):02d}",
        "address": _address(rng),
        "updated_at": timestamp(cfg.start_date),
    }


def _product(cfg: ShopConfig, n: int) -> dict:
    rng = random.Random(f"{cfg.seed}:product:{n}")
    category = rng.choice(tuple(_CATEGORIES))
    return {
        "product_id": f"P{n:04d}",
        "name": f"{rng.choice(_ADJECTIVES)} {rng.choice(_CATEGORIES[category])}",
        "category": category,
        "price": rng.randrange(100, 20_000) / 100,
        "updated_at": timestamp(cfg.start_date),
    }


@lru_cache(maxsize=4)
def _customers(cfg: ShopConfig, day: int) -> tuple[dict, ...]:
    rows = [_customer(cfg, n) for n in range(1, CUSTOMERS + 1)]
    for k in range(1, day + 1):
        rng = random.Random(f"{cfg.seed}:customer-changes:{k}")
        changed_at = timestamp(day_date(cfg, k))
        for i in rng.sample(range(CUSTOMERS), _count(CUSTOMERS, ADDRESS_CHANGE_RATE)):
            rows[i] |= {"address": _address(rng), "updated_at": changed_at}
        for i in rng.sample(range(CUSTOMERS), _count(CUSTOMERS, EMAIL_CHANGE_RATE)):
            user = rows[i]["name"].replace(" ", ".").lower()
            rows[i] |= {"email": f"{user}.{i + 1}.d{k}@example.org", "updated_at": changed_at}
    kinds = INVALID_KINDS["customers"]
    for j in range(_count(CUSTOMERS, INVALID_RATE)):
        row, kind = _customer(cfg, CUSTOMERS + 1 + j), kinds[j % len(kinds)]
        if kind == "null_name":
            row["name"] = None
        elif kind == "null_email":
            row["email"] = None
        else:
            row["email"] = "not-an-email"
        rows.append(row)
    return tuple(rows)


@lru_cache(maxsize=4)
def _products(cfg: ShopConfig, day: int) -> tuple[dict, ...]:
    rows = [_product(cfg, n) for n in range(1, PRODUCTS + 1)]
    for k in range(1, day + 1):
        rng = random.Random(f"{cfg.seed}:price-changes:{k}")
        for i in rng.sample(range(PRODUCTS), _count(PRODUCTS, PRICE_CHANGE_RATE)):
            cents = round(rows[i]["price"] * 100)
            step = max(1, cents * rng.randrange(1, 11) // 100)  # 1-10 %
            cents = cents - step if rng.random() < 0.5 and cents - step >= 100 else cents + step
            rows[i] |= {"price": cents / 100, "updated_at": timestamp(day_date(cfg, k))}
    kinds = INVALID_KINDS["products"]
    for j in range(_count(PRODUCTS, INVALID_RATE)):
        row, kind = _product(cfg, PRODUCTS + 1 + j), kinds[j % len(kinds)]
        if kind == "null_name":
            row["name"] = None
        else:
            row["price"] = -row["price"]
        rows.append(row)
    return tuple(rows)


def _check_day(day: int) -> None:
    if not 0 <= day <= MAX_DAY:
        raise ValueError(f"day must be in 0..{MAX_DAY}")


def customers(cfg: ShopConfig, day: int = 0) -> tuple[dict, ...]:
    """Every customer as of simulated day `day`, ordered by id, invalid ones last. Do not mutate the records."""
    _check_day(day)
    return _customers(cfg, day)


def products(cfg: ShopConfig, day: int = 0) -> tuple[dict, ...]:
    """Every product as of simulated day `day`, ordered by id, invalid ones last. Do not mutate the records."""
    _check_day(day)
    return _products(cfg, day)


def price_cents(cfg: ShopConfig, day: int) -> list[int]:
    """Price of each valid product as of `day`, in cents; index 0 is P0001."""
    return [round(p["price"] * 100) for p in products(cfg, day)[:PRODUCTS]]


def injected(entity: str) -> dict[str, int]:
    """Invalid records per kind that the API serves for `customers` or `products` (for the manifest, ADR-0005 s1)."""
    total = {"customers": CUSTOMERS, "products": PRODUCTS}[entity]
    kinds = INVALID_KINDS[entity]
    n = _count(total, INVALID_RATE)
    return {kind: len(range(i, n, len(kinds))) for i, kind in enumerate(kinds)}
