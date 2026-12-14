"""The shop data model (ingestion/shop.py) and its HTTP API (ingestion/shop_api.py), over a real local socket."""

import json
import threading
import urllib.error
import urllib.request

import pytest

from ingestion import shop, shop_api

CFG = shop.ShopConfig()


def split(records, total):
    return records[:total], records[total:]


def test_records_are_deterministic_and_seeded():
    other = shop.ShopConfig(seed=1)
    for entity in (shop.customers, shop.products):
        first = entity(CFG, 2)
        shop._customers.cache_clear()
        shop._products.cache_clear()
        assert entity(CFG, 2) == first != entity(other, 2)


@pytest.mark.parametrize(
    ("entity", "total", "key"), [("customers", 2_000, "customer_id"), ("products", 500, "product_id")]
)
def test_valid_and_injected_invalid_records(entity, total, key):
    valid, bad = split(getattr(shop, entity)(CFG), total)
    assert len({r[key] for r in (*valid, *bad)}) == total + len(bad)
    assert {r["updated_at"] for r in (*valid, *bad)} == {"2026-01-01T00:00:00Z"}
    assert len(bad) == sum(shop.injected(entity).values()) > 0

    def is_valid(r):
        if entity == "products":
            return bool(r["name"]) and r["price"] > 0
        return bool(r["name"]) and "@" in (r["email"] or "")

    assert all(map(is_valid, valid)) and not any(map(is_valid, bad))


def test_customers_have_the_tagged_fake_pii():
    assert shop.PII_COLUMNS == ("name", "email", "phone", "address")
    for c in shop.customers(CFG)[: shop.CUSTOMERS]:
        assert all(c[column] for column in shop.PII_COLUMNS)
        assert c["email"].endswith("@example.com") and "-555-01" in c["phone"]


def test_each_day_changes_a_few_addresses_emails_and_prices():
    for day in (1, 2):
        stamp = ("2026-01-31T00:00:00Z", "2026-02-01T00:00:00Z")[day - 1]
        before, after = shop.customers(CFG, day - 1), shop.customers(CFG, day)
        moved = sum(a["address"] != b["address"] for a, b in zip(before, after, strict=True))
        renamed = sum(a["email"] != b["email"] for a, b in zip(before, after, strict=True))
        assert moved == renamed == 20
        for a, b in zip(before, after, strict=True):
            assert b["updated_at"] == (stamp if a != b else a["updated_at"])
        old, new = shop.products(CFG, day - 1), shop.products(CFG, day)
        repriced = [b for a, b in zip(old, new, strict=True) if a != b]
        assert len(repriced) == 10 and all(p["updated_at"] == stamp and p["price"] >= 1 for p in repriced)


@pytest.fixture
def serve():
    servers = []

    def start(rate_limit_every=0):
        server = shop_api.ShopServer(("127.0.0.1", 0), CFG, rate_limit_every)
        server.RequestHandlerClass.log_message = lambda *args: None
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)

        def get(path):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{server.server_port}{path}", timeout=10) as r:
                    return r.status, json.load(r), r.headers
            except urllib.error.HTTPError as e:
                return e.code, json.load(e), e.headers

        return get

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.mark.parametrize("entity", ["customers", "products"])
def test_pages_add_up_to_the_seeded_records(serve, entity):
    get = serve()
    status, first, _ = get(f"/{entity}?page_size=300")
    rows = list(first["data"])
    for page in range(2, first["total_pages"] + 1):
        rows += get(f"/{entity}?page_size=300&page={page}")[1]["data"]
    assert status == 200 and rows == list(getattr(shop, entity)(CFG)) and first["total"] == len(rows)
    assert get(f"/{entity}?page=999")[1]["data"] == []
    assert len(get(f"/{entity}")[1]["data"]) == shop_api.DEFAULT_PAGE_SIZE


def test_updated_since_returns_only_the_changes_of_the_day(serve):
    get = serve()
    body = get("/customers?as_of_day=1&updated_since=2026-01-31T00:00:00Z&page_size=1000")[1]
    assert body["data"] == [c for c in shop.customers(CFG, 1) if c["updated_at"] == "2026-01-31T00:00:00Z"]
    assert 20 <= body["total"] <= 40
    assert get("/products?as_of_day=1&updated_since=2026-01-31")[1]["total"] == 10
    assert get("/products?as_of_day=1&updated_since=2026-01-01T00:00:00%2B00:00")[1]["total"] == 505  # inclusive
    empty = get("/products?updated_since=2026-02-01")[1]
    assert (empty["data"], empty["total"], empty["total_pages"]) == ([], 0, 1)


def test_occasional_429_with_retry_after_and_the_retry_succeeds(serve):
    get = serve(rate_limit_every=3)
    statuses = []
    for _ in range(6):
        assert get("/health")[0] == 200  # not counted, never refused
        status, _, headers = get("/products")
        statuses.append(status)
        assert headers["Retry-After"] == ("1" if status == 429 else None)
    assert statuses == [200, 200, 429, 200, 200, 429]


@pytest.mark.parametrize(
    "query",
    ["page=0", "page=x", "page_size=0", "page_size=1001", "as_of_day=-1", "as_of_day=99999", "updated_since=soon"],
)
def test_bad_parameters_are_rejected(serve, query):
    status, body, _ = serve()(f"/customers?{query}")
    assert status == 400 and query.split("=")[0].removeprefix("as_of_") in body["error"]


def test_unknown_path_and_bad_rate_limit(serve):
    assert serve()("/orders")[0] == 404
    with pytest.raises(ValueError):
        shop_api.ShopServer(("127.0.0.1", 0), CFG, 1)


def test_the_server_needs_only_the_standard_library():
    import subprocess
    import sys

    code = "import sys, ingestion.shop_api; sys.exit(any(m in sys.modules for m in ('boto3', 'botocore')))"
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0
