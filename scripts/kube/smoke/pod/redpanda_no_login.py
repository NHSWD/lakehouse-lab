# run in dagster-daemon, which both ports admit. Each refusal is paired with the same request logged in, so a network
# failure cannot pass for a refusal; prints `done` alone
import base64
import os
import urllib.error
import urllib.request

from confluent_kafka import KafkaException
from confluent_kafka.admin import AdminClient

from ingestion.clickstream import KAFKA_USER, kafka_auth

password = os.environ["REDPANDA_PASSWORD"]


def topics(auth):
    AdminClient({"bootstrap.servers": os.environ["KAFKA_BROKERS"], **auth}).list_topics(timeout=10)


topics(kafka_auth(password))
for label, auth in (("no", {}), ("a wrong", kafka_auth("wrong"))):
    try:
        topics(auth)
    except KafkaException:
        pass
    else:
        raise SystemExit(f"Kafka API answered a request with {label} login")


def status(secret):
    basic = base64.b64encode(f"{KAFKA_USER}:{secret}".encode()).decode()
    headers = {"Authorization": f"Basic {basic}"} if secret else {}
    req = urllib.request.Request("http://redpanda:9644/v1/security/users", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code


got = (status(password), status(None), status("wrong"))
assert got[0] == 200 and set(got[1:]) <= {401, 403}, f"admin API, (logged in, no login, wrong password): {got}"
print("done")
