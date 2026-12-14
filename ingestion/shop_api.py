"""Mock shop REST API (ADR-0005 s3): `python -m ingestion.shop_api`. Stdlib only, no data state.

    GET /customers, GET /products
        page=1          page number, from 1
        page_size=100   1..1000
        updated_since=  ISO-8601 UTC timestamp or date; returns records with updated_at >= it (inclusive)
        as_of_day=0     simulated day; the caller passes it
      -> {"data": [...], "page": 1, "page_size": 100, "total": 2020, "total_pages": 21}
    GET /health -> {"status": "ok"}

Every Nth data request (--rate-limit-every, default 10, 0 disables) gets `429` with `Retry-After`. The request counter
is the only thing kept in memory between requests; a retry of the refused request succeeds.

No authentication: the service has an internal port only. It binds 127.0.0.1 unless --host says otherwise.
The seed, start date and history length must equal the generator's (the defaults are the same).
"""

from __future__ import annotations

import argparse
import itertools
import json
import math
import os
from datetime import UTC, date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from ingestion import shop

DEFAULT_PORT = 8000
DEFAULT_PAGE_SIZE = 100
MAX_PAGE_SIZE = 1_000
DEFAULT_RATE_LIMIT_EVERY = 10
RETRY_AFTER = 1  # seconds
ENTITIES = {"/customers": shop.customers, "/products": shop.products}


def _integer(params: dict[str, str], name: str, default: int, low: int, high: int | None = None) -> int:
    raw = params.get(name, str(default))
    try:
        value = int(raw)
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None
    if value < low or (high is not None and value > high):
        raise ValueError(f"{name} must be >= {low}" + (f" and <= {high}" if high is not None else ""))
    return value


def _since(raw: str) -> datetime:
    try:
        value = datetime.fromisoformat(raw)
    except ValueError:
        raise ValueError("updated_since must be an ISO-8601 date or timestamp") from None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def page(records: tuple[dict, ...], params: dict[str, str]) -> dict:
    """Filter by updated_since and cut one page."""
    number = _integer(params, "page", 1, 1)
    size = _integer(params, "page_size", DEFAULT_PAGE_SIZE, 1, MAX_PAGE_SIZE)
    if "updated_since" in params:
        since = _since(params["updated_since"])
        records = [r for r in records if datetime.fromisoformat(r["updated_at"]) >= since]
    return {
        "data": list(records[(number - 1) * size : number * size]),
        "page": number,
        "page_size": size,
        "total": len(records),
        "total_pages": max(1, math.ceil(len(records) / size)),
    }


class ShopServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address: tuple[str, int], cfg: shop.ShopConfig, rate_limit_every: int) -> None:
        if rate_limit_every < 0 or rate_limit_every == 1:
            raise ValueError("rate_limit_every must be 0 (off) or at least 2")
        self.cfg = cfg
        self.rate_limit_every = rate_limit_every
        self.requests = itertools.count(1)
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: ShopServer

    def do_GET(self) -> None:
        url = urlsplit(self.path)
        if url.path == "/health":
            return self.reply(200, {"status": "ok"})
        entity = ENTITIES.get(url.path)
        if entity is None:
            return self.reply(404, {"error": "not found"})
        every = self.server.rate_limit_every
        if every and next(self.server.requests) % every == 0:
            return self.reply(429, {"error": "too many requests"}, {"Retry-After": str(RETRY_AFTER)})
        params = {k: v[-1] for k, v in parse_qs(url.query, keep_blank_values=True).items()}
        try:
            records = entity(self.server.cfg, _integer(params, "as_of_day", 0, 0, shop.MAX_DAY))
            body = page(records, params)
        except ValueError as e:
            return self.reply(400, {"error": str(e)})
        return self.reply(200, body)

    def reply(self, status: int, body: dict, headers: dict[str, str] | None = None) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        for name, value in {"Content-Type": "application/json", "Content-Length": len(data), **(headers or {})}.items():
            self.send_header(name, str(value))
        self.end_headers()
        self.wfile.write(data)


def main(argv: list[str] | None = None) -> None:
    env = os.environ
    p = argparse.ArgumentParser(description="Mock shop REST API.")
    p.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 inside a container")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--seed", type=int, default=env.get("SHOP_SEED", shop.DEFAULT_SEED))
    p.add_argument("--start-date", type=date.fromisoformat, default=shop.DEFAULT_START_DATE)
    p.add_argument("--history-days", type=int, default=shop.DEFAULT_HISTORY_DAYS)
    p.add_argument("--rate-limit-every", type=int, default=DEFAULT_RATE_LIMIT_EVERY)
    a = p.parse_args(argv)
    cfg = shop.ShopConfig(seed=a.seed, start_date=a.start_date, history_days=a.history_days)
    server = ShopServer((a.host, a.port), cfg, a.rate_limit_every)
    print(f"shop API on {a.host}:{server.server_port}", flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
