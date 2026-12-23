"""Clickstream producer: deterministic JSON events into the Redpanda topic `clickstream` (ADR-0005 s4).

`events()` is pure and stdlib only: the same (seed, count, start date) always gives the same events, in the same order.
`python -m ingestion.clickstream` creates the topic (3 partitions) if missing, sends the events and exits. Delivery
is checked: every event must be acknowledged by the broker, or the run fails. Sending the same set twice duplicates
it, which is allowed (bronze is at-least-once; silver removes duplicates by `event_id`).

Event (JSON object, keyed by `session_id` so one session stays in one partition):
    event_id     "E" + 9 digits, unique per event
    session_id   "S" + 7 digits
    customer_id  shop customer ("C" + 6 digits), null for an anonymous session
    event_type   page_view, add_to_cart or purchase
    product_id   "P" + 4 digits, null for a page that is not a product page
    url          path of the page
    event_ts     UTC, ISO 8601, inside the history window, non-decreasing in send order
"""

from __future__ import annotations

import argparse
import json
import os
import random
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

from ingestion import shop

TOPIC = "clickstream"
PARTITIONS = 3
DEFAULT_EVENTS = 100_000
MAX_EVENTS = 5_000_000
DEFAULT_SEED = shop.DEFAULT_SEED
KAFKA_USER = "kafka"  # the broker's one account (ADR-0013); its password is $REDPANDA_PASSWORD
EVENT_TYPES = ("page_view", "add_to_cart", "purchase")
EVENT_WEIGHTS = (80, 15, 5)
PAGES = ("/", "/search", "/cart", "/checkout")
ANONYMOUS_RATE = 0.3
PRODUCT_PAGE_RATE = 0.7
SESSION_EVENTS = 8  # mean events per session


def events(
    count: int = DEFAULT_EVENTS, seed: int = DEFAULT_SEED, start_date: date = shop.DEFAULT_START_DATE
) -> Iterator[dict]:
    """`count` events over the 30-day history from `start_date`; a pure function of the arguments."""
    if not 0 < count <= MAX_EVENTS:
        raise ValueError(f"events must be 1..{MAX_EVENTS}, got {count}")
    rng = random.Random(f"clickstream:{seed}")
    start = datetime(start_date.year, start_date.month, start_date.day, tzinfo=UTC)
    span = shop.DEFAULT_HISTORY_DAYS * 86_400
    session = 0
    left = 0
    customer: str | None = None
    for n in range(1, count + 1):
        if left == 0:
            session += 1
            left = rng.randint(1, 2 * SESSION_EVENTS - 1)
            customer = None if rng.random() < ANONYMOUS_RATE else f"C{rng.randrange(1, shop.CUSTOMERS + 1):06d}"
        left -= 1
        kind = rng.choices(EVENT_TYPES, EVENT_WEIGHTS)[0]
        on_product = kind != "page_view" or rng.random() < PRODUCT_PAGE_RATE
        product = f"P{rng.randrange(1, shop.PRODUCTS + 1):04d}" if on_product else None
        ts = start + timedelta(seconds=(n - 1) * span // count)
        yield {
            "event_id": f"E{n:09d}",
            "session_id": f"S{session:07d}",
            "customer_id": customer,
            "event_type": kind,
            "product_id": product,
            "url": f"/product/{product}" if product and kind == "page_view" else rng.choice(PAGES),
            "event_ts": ts.isoformat().replace("+00:00", "Z"),
        }


def kafka_auth(password: str) -> dict[str, str]:
    """librdkafka settings of the SASL login; the connection stays plaintext inside the cluster."""
    return {
        "security.protocol": "SASL_PLAINTEXT",
        "sasl.mechanism": "SCRAM-SHA-256",
        "sasl.username": KAFKA_USER,
        "sasl.password": password,
    }


def produce(brokers: str, password: str, count: int, seed: int, start_date: date) -> int:
    """Create the topic if missing, send the events, wait for every acknowledgement; returns the number sent."""
    from confluent_kafka import KafkaException, Producer
    from confluent_kafka.admin import AdminClient, NewTopic

    server = {"bootstrap.servers": brokers, **kafka_auth(password)}
    admin = AdminClient(server)
    created = admin.create_topics([NewTopic(TOPIC, num_partitions=PARTITIONS, replication_factor=1)])
    for future in created.values():
        try:
            future.result()
        except KafkaException as e:
            if e.args[0].name() != "TOPIC_ALREADY_EXISTS":
                raise
    meta = admin.list_topics(TOPIC, timeout=15).topics[TOPIC]
    if len(meta.partitions) != PARTITIONS:
        raise RuntimeError(f"topic {TOPIC} has {len(meta.partitions)} partitions, expected {PARTITIONS}: reset it")

    failed: list[str] = []

    def done(err, _msg) -> None:
        if err is not None:
            failed.append(str(err))

    # a small client queue keeps the container within its 64 MiB; enable.idempotence avoids producer-side duplicates
    producer = Producer(
        {
            **server,
            "enable.idempotence": True,
            "acks": "all",
            "linger.ms": 20,
            "queue.buffering.max.messages": 20_000,
            "queue.buffering.max.kbytes": 8_192,
        }
    )
    sent = 0
    for event in events(count, seed, start_date):
        while True:
            try:
                producer.produce(
                    TOPIC, json.dumps(event, separators=(",", ":")), key=event["session_id"], on_delivery=done
                )
                break
            except BufferError:
                producer.poll(0.5)
        sent += 1
        if sent % 1_000 == 0:
            producer.poll(0)
    remaining = producer.flush(120)
    if remaining or failed:
        raise RuntimeError(f"{remaining} event(s) unsent, {len(failed)} failed, first: {failed[:1]}")
    return sent


def main(argv: list[str] | None = None, env=os.environ) -> None:
    p = argparse.ArgumentParser(description="Produce deterministic clickstream events into Redpanda.")
    p.add_argument("--events", type=int, default=int(env.get("CLICKSTREAM_EVENTS", DEFAULT_EVENTS)))
    p.add_argument("--seed", type=int, default=DEFAULT_SEED)
    p.add_argument("--start-date", type=date.fromisoformat, default=shop.DEFAULT_START_DATE)
    p.add_argument(
        "--brokers",
        default=env.get("KAFKA_BROKERS"),
        required="KAFKA_BROKERS" not in env,
        help="Kafka bootstrap servers (default: $KAFKA_BROKERS)",
    )
    a = p.parse_args(argv)
    if not env.get("REDPANDA_PASSWORD"):
        raise SystemExit("error: REDPANDA_PASSWORD is not set")
    try:
        next(events(a.events, a.seed, a.start_date))  # validates the arguments before connecting
        sent = produce(a.brokers, env["REDPANDA_PASSWORD"], a.events, a.seed, a.start_date)
    except (ValueError, RuntimeError) as e:
        raise SystemExit(f"error: {e}") from e
    print(f"clickstream: topic={TOPIC} events_sent={sent} seed={a.seed} first=E{1:09d} last=E{sent:09d}")


if __name__ == "__main__":
    main()
