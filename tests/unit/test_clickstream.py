"""Pure logic of the clickstream producer and sink (issue #120). Redpanda and Spark are exercised live."""

import json
from datetime import date, datetime

import pytest

from ingestion import clickstream, shop
from spark import clickstream as sink

ENV = {
    "SPARK_REMOTE": "sc://spark:15002",
    "KAFKA_BROKERS": "redpanda:9092",
    "REDPANDA_PASSWORD": "secret",
    "POLARIS_CATALOG": "lakehouse",
    "S3_BUCKET_WAREHOUSE": "warehouse",
}


def test_events_are_deterministic_and_unique():
    a = list(clickstream.events(2_000, 7))
    assert a == list(clickstream.events(2_000, 7))
    assert a != list(clickstream.events(2_000, 8))
    assert len({e["event_id"] for e in a}) == 2_000


def test_the_default_is_100k_events():
    assert clickstream.DEFAULT_EVENTS == 100_000


def test_event_shape_and_references():
    start = date(2026, 1, 1)
    last = None
    for e in clickstream.events(3_000, 1, start):
        assert list(e) == ["event_id", "session_id", "customer_id", "event_type", "product_id", "url", "event_ts"]
        assert e["event_type"] in clickstream.EVENT_TYPES
        assert e["customer_id"] is None or 1 <= int(e["customer_id"][1:]) <= shop.CUSTOMERS
        assert e["product_id"] is None or 1 <= int(e["product_id"][1:]) <= shop.PRODUCTS
        ts = datetime.fromisoformat(e["event_ts"].replace("Z", "+00:00"))
        assert ts.date() >= start and (last is None or ts >= last)
        last = ts
        json.dumps(e)


def test_a_session_has_one_customer():
    seen: dict[str, str | None] = {}
    for e in clickstream.events(5_000, 3):
        assert seen.setdefault(e["session_id"], e["customer_id"]) == e["customer_id"]


@pytest.mark.parametrize("count", [0, -1, clickstream.MAX_EVENTS + 1])
def test_event_count_is_bounded(count):
    with pytest.raises(ValueError):
        next(clickstream.events(count))


def test_sink_settings_and_checkpoint():
    cfg = sink.settings(ENV)
    assert cfg["KAFKA_BROKERS"] == "redpanda:9092" and cfg["CLICKSTREAM_MAX_OFFSETS"] == "20000"
    assert sink.checkpoint_location(cfg) == "s3a://warehouse/_checkpoints/bronze.clickstream"


@pytest.mark.parametrize("missing", sink.REQUIRED_ENV)
def test_sink_needs_its_environment(missing):
    with pytest.raises(SystemExit, match=missing):
        sink.settings({k: v for k, v in ENV.items() if k != missing})


@pytest.mark.parametrize("bad", ["0", "-5", "x", "1.5"])
def test_sink_rejects_a_bad_batch_size(bad):
    with pytest.raises(SystemExit):
        sink.settings({**ENV, "CLICKSTREAM_MAX_OFFSETS": bad})


def test_both_clients_log_in_with_the_same_account():
    producer, stream = clickstream.kafka_auth("pw"), sink.kafka_auth("pw")
    assert producer["sasl.username"] == clickstream.KAFKA_USER == sink.KAFKA_USER
    assert producer["sasl.mechanism"] == stream["kafka.sasl.mechanism"] == "SCRAM-SHA-256"
    assert producer["security.protocol"] == stream["kafka.security.protocol"] == "SASL_PLAINTEXT"
    assert f'username="{sink.KAFKA_USER}" password="pw";' in stream["kafka.sasl.jaas.config"]
    assert 'password="a\\"b\\\\c";' in sink.kafka_auth('a"b\\c')["kafka.sasl.jaas.config"]


def test_the_producer_refuses_to_start_without_the_password():
    with pytest.raises(SystemExit, match="REDPANDA_PASSWORD"):
        clickstream.main([], env={"KAFKA_BROKERS": "redpanda:9092"})


def test_no_column_is_named_partition():
    assert "_partition" not in [c.split()[0] for c in sink.COLUMNS.split(", ")]
