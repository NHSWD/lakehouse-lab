"""Seeded, deterministic `orders` generator for the M1 landing bucket.

Format: CSV (stdlib `csv`, no pyarrow). Why CSV and not Parquet: injected invalid rows must be able to violate the
schema (unparsable timestamp, empty customer id, negative amount), which a typed Parquet column cannot hold; CSV also
keeps the dependency set to boto3 only. Spark reads every column as a string and bronze keeps them raw (ADR-0003).

Schema (fixed, header row always present, column order stable):
    order_id     str   "O" + 10 digits, unique among valid rows
    customer_id  str   "C" + 6 digits (generic fake id, no PII); empty in `null_customer` invalid rows
    order_ts     str   ISO-8601 UTC "YYYY-MM-DDTHH:MM:SSZ"; garbage in `bad_timestamp` invalid rows
    status       str   one of STATUSES; "unknown" in `bad_status` invalid rows
    amount       str   decimal with 2 places, > 0; negative in `negative_amount` invalid rows

Writing to S3 (`S3Sink`) reads S3_BUCKET_LANDING, S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY and S3_SECRET_KEY, all
required and without defaults; the values live in .env.example. The bucket must exist: it is never created here
(SeaweedFS would create it implicitly on the first write, so it is checked first). `LocalSink` needs none of them.
A run first removes the manifest and the earlier run's `orders/` files, so no stale file stays in landing.

Layout: s3://<bucket>/orders/dt=YYYY-MM-DD/orders-NNNNN.csv, dt = the date part of order_ts of the rows in the file
(for `bad_timestamp` rows, the dt of the partition they were assigned to). Manifest:
s3://<bucket>/_manifests/orders/manifest.json (outside `orders/` so a Spark read of `orders/dt=*` never picks it up).

Reconciliation contract (M1): landing rows = rows_written; bronze = rows_written; silver = rows_written -
duplicates_injected - invalid_injected. Duplicates are exact copies of an earlier valid row in the same partition;
invalid rows have their own unique order_ids, so the two sets never overlap.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import random
import re
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Protocol

COLUMNS = ("order_id", "customer_id", "order_ts", "status", "amount")
STATUSES = ("placed", "paid", "shipped", "delivered", "cancelled")
INVALID_KINDS = ("null_customer", "bad_timestamp", "bad_status", "negative_amount")
DEFAULT_ORDERS = 10_000
MAX_ORDERS = 1_000_000
DEFAULT_START_DATE = date(2026, 1, 1)
DEFAULT_DAYS = 30
ROWS_PER_FILE = 50_000
SOURCE = "orders"
MANIFEST_KEY = f"_manifests/{SOURCE}/manifest.json"
# the only keys a run may delete: files this generator wrote
DATA_KEY = re.compile(rf"{SOURCE}/dt=\d{{4}}-\d\d-\d\d/{SOURCE}-\d{{5,}}\.csv")
S3_ENV = ("S3_BUCKET_LANDING", "S3_ENDPOINT", "S3_REGION", "S3_ACCESS_KEY", "S3_SECRET_KEY")


@dataclass(frozen=True)
class Config:
    seed: int = 42
    orders: int = DEFAULT_ORDERS  # valid, distinct orders; duplicates and invalid rows come on top
    duplicate_rate: float = 0.02
    invalid_rate: float = 0.01
    start_date: date = DEFAULT_START_DATE
    days: int = DEFAULT_DAYS
    rows_per_file: int = ROWS_PER_FILE

    def __post_init__(self) -> None:
        if not 1 <= self.orders <= MAX_ORDERS:
            raise ValueError(f"orders must be in 1..{MAX_ORDERS}")
        if not (0 <= self.duplicate_rate <= 1 and 0 <= self.invalid_rate <= 1):
            raise ValueError("rates must be in 0..1")
        if self.days < 1 or self.rows_per_file < 1:
            raise ValueError("days and rows_per_file must be >= 1")


class Sink(Protocol):
    def prepare(self) -> None: ...

    def put(self, key: str, data: bytes) -> None: ...

    def get(self, key: str) -> bytes: ...


class LocalSink:
    """Writes keys under a local directory (tests, offline runs)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def prepare(self) -> None:
        """Remove the manifest, then the data files of an earlier run."""
        (self.root / MANIFEST_KEY).unlink(missing_ok=True)
        for path in self.root.glob(f"{SOURCE}/dt=*/*.csv"):
            if DATA_KEY.fullmatch(path.relative_to(self.root).as_posix()):
                path.unlink()

    def put(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)

    def get(self, key: str) -> bytes:
        return (self.root / key).read_bytes()


class S3Sink:
    """Writes to the landing bucket (SeaweedFS, path-style). Every setting comes from the environment (S3_ENV)."""

    def __init__(self, env: Mapping[str, str] | None = None, client=None) -> None:
        env = os.environ if env is None else env
        # an injected client brings its own endpoint and credentials
        required = S3_ENV if client is None else S3_ENV[:1]
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ValueError(f"missing environment variables: {', '.join(missing)}")
        self.bucket = env["S3_BUCKET_LANDING"]
        if client is None:
            import boto3
            from botocore.config import Config as BotoConfig

            client = boto3.client(
                "s3",
                endpoint_url=env["S3_ENDPOINT"],
                aws_access_key_id=env["S3_ACCESS_KEY"],
                aws_secret_access_key=env["S3_SECRET_KEY"],
                region_name=env["S3_REGION"],
                config=BotoConfig(s3={"addressing_style": "path"}),
            )
        self.client = client

    def prepare(self) -> None:
        """Fail if the bucket is missing (before any write), then remove the manifest and an earlier run's files."""
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            raise RuntimeError(
                f"landing bucket {self.bucket!r} (S3_BUCKET_LANDING) is not accessible (HTTP {code}); "
                "the generator does not create buckets"
            ) from e
        self.client.delete_object(Bucket=self.bucket, Key=MANIFEST_KEY)
        pages = self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=f"{SOURCE}/")
        stale = [o["Key"] for page in pages for o in page.get("Contents", []) if DATA_KEY.fullmatch(o["Key"])]
        for key in stale:
            self.client.delete_object(Bucket=self.bucket, Key=key)

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data)

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()


@dataclass
class Manifest:
    seed: int
    source: str = SOURCE
    columns: list[str] = field(default_factory=lambda: list(COLUMNS))
    valid_orders: int = 0
    duplicates_injected: int = 0
    invalid_injected: int = 0
    invalid_by_kind: dict[str, int] = field(default_factory=dict)
    rows_written: int = 0
    files: list[dict] = field(default_factory=list)  # {key, rows, sha256}

    def to_json(self) -> str:
        return json.dumps(self.__dict__, indent=2, sort_keys=True) + "\n"


def _valid_row(rng: random.Random, n: int, day: date) -> list[str]:
    ts = f"{day.isoformat()}T{rng.randrange(24):02d}:{rng.randrange(60):02d}:{rng.randrange(60):02d}Z"
    amount = rng.randrange(100, 50_000) / 100
    return [f"O{n:010d}", f"C{rng.randrange(1, 5001):06d}", ts, rng.choice(STATUSES), f"{amount:.2f}"]


def _break(rng: random.Random, row: list[str]) -> tuple[str, list[str]]:
    kind = rng.choice(INVALID_KINDS)
    row = list(row)
    if kind == "null_customer":
        row[1] = ""
    elif kind == "bad_timestamp":
        row[2] = "not-a-timestamp"
    elif kind == "bad_status":
        row[3] = "unknown"
    else:
        row[4] = f"-{row[4]}"
    return kind, row


def generate(cfg: Config) -> tuple[dict[date, list[list[str]]], Manifest]:
    """Pure, deterministic: same Config -> same rows and counts. No clock, no I/O."""
    rng = random.Random(cfg.seed)
    days = [cfg.start_date + timedelta(days=i) for i in range(cfg.days)]
    parts: dict[date, list[list[str]]] = {d: [] for d in days}
    man = Manifest(seed=cfg.seed, valid_orders=cfg.orders, invalid_by_kind=dict.fromkeys(INVALID_KINDS, 0))

    n_dup = round(cfg.orders * cfg.duplicate_rate)
    n_bad = round(cfg.orders * cfg.invalid_rate)
    valid: list[tuple[date, list[str]]] = []
    for i in range(1, cfg.orders + 1):
        day = days[rng.randrange(len(days))]
        row = _valid_row(rng, i, day)
        parts[day].append(row)
        valid.append((day, row))
    for _ in range(n_dup):  # exact copy of an earlier valid row, same partition
        day, row = valid[rng.randrange(len(valid))]
        parts[day].append(list(row))
        man.duplicates_injected += 1
    for k in range(n_bad):  # new unique id, one defect each
        day = days[rng.randrange(len(days))]
        kind, row = _break(rng, _valid_row(rng, cfg.orders + 1 + k, day))
        parts[day].append(row)
        man.invalid_by_kind[kind] += 1
        man.invalid_injected += 1
    for rows in parts.values():  # interleave duplicates/invalid with valid rows, deterministically
        rng.shuffle(rows)
    man.rows_written = sum(len(r) for r in parts.values())
    return parts, man


def _chunks(rows: list[list[str]], size: int) -> Iterator[list[list[str]]]:
    for i in range(0, len(rows), size):
        yield rows[i : i + size]


def partition_key(day: date, file_no: int) -> str:
    return f"{SOURCE}/dt={day.isoformat()}/{SOURCE}-{file_no:05d}.csv"


def write_orders(cfg: Config, sink: Sink) -> Manifest:
    """Generate and write all files, then the manifest last (its presence marks a complete run)."""
    parts, man = generate(cfg)
    sink.prepare()
    for day in sorted(parts):
        for n, chunk in enumerate(_chunks(parts[day], cfg.rows_per_file)):
            buf = io.StringIO(newline="")
            w = csv.writer(buf, lineterminator="\n")
            w.writerow(COLUMNS)
            w.writerows(chunk)
            data = buf.getvalue().encode()
            key = partition_key(day, n)
            sink.put(key, data)
            man.files.append({"key": key, "rows": len(chunk), "sha256": hashlib.sha256(data).hexdigest()})
    sink.put(MANIFEST_KEY, man.to_json().encode())
    return man


def verify_landing(sink: Sink) -> dict:
    """Check the landed files against the manifest (checksums, row total); returns the manifest."""
    man = json.loads(sink.get(MANIFEST_KEY))
    for f in man["files"]:
        if hashlib.sha256(sink.get(f["key"])).hexdigest() != f["sha256"]:
            raise ValueError(f"landing file {f['key']} does not match its manifest checksum")
    rows = sum(f["rows"] for f in man["files"])
    if not man["files"] or rows != man["rows_written"]:
        raise ValueError(
            f"landing manifest is inconsistent: files add up to {rows}, rows_written {man['rows_written']}"
        )
    return man
