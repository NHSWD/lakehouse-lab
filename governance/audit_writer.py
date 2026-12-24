#!/usr/bin/env python3
"""Audit writer (issue #149, ADR-0006 s7): lands Trino query and Keycloak login events in `<catalog>.audit.events`.

Runs as the `audit-writer` container (stdlib only, this file is bind-mounted into a plain Python image):
- Trino's `http` event listener POSTs every completed query here (`POST /`, bearer `AUDIT_INGEST_TOKEN`).
- A poller reads the realm's login events from the Keycloak admin API (its service account holds `view-events`
  and the `kc-admin-api` scope that Keycloak 26.8 demands).
- Rows are INSERTed through Trino over HTTPS as `service-account-svc-audit-writer`: the `audit` schema only.
  Its own statements are not audited (they would audit themselves forever).

Columns: `principal` is the authenticated caller (`svc-cube` for Cube), `user_name` the effective persona,
`agent_account` is set when the two differ. A query the agent asked Cube for also has `client_tags` = `ai-agent` and
`source` = `cube-rest` (ADR-0008 s4), so one row names the persona, `svc-cube` and `ai-agent`. A query row also says
whether a mask or a row filter applied and keeps the tables and columns it read. A dead receiver never fails a query
(the listener only logs); rows for a dead Trino are retried, never dropped.

Every INSERT is an Iceberg snapshot and a metadata file, and Polaris holds the current metadata in its heap, so
the writer also maintains its table (issue #405): at start and then hourly it expires snapshots older than an hour
and removes unreferenced files older than 7 days. Rows stay; only time travel further back than an hour is lost.
"""

from __future__ import annotations

import hmac
import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

WRITER_USER = "service-account-svc-audit-writer"
TABLE = "events"
COLUMNS = (
    ("event_type", "varchar"),  # query | login
    ("event_time", "timestamp(6) with time zone"),
    ("principal", "varchar"),  # authenticated identity (the real caller)
    ("user_name", "varchar"),  # effective user (the persona; equals principal unless impersonated)
    ("agent_account", "varchar"),  # the service account that ran the query as user_name, else NULL
    ("query_id", "varchar"),
    ("state", "varchar"),  # FINISHED | FAILED for queries; the Keycloak event type for logins
    ("query", "varchar"),
    ("tables", "varchar"),  # JSON: tables and columns read, masks and row filters applied
    ("masked", "boolean"),
    ("filtered", "boolean"),
    ("failure", "varchar"),
    ("elapsed_ms", "bigint"),
    ("client_address", "varchar"),
    ("client_id", "varchar"),  # Keycloak client of a login
    ("detail", "varchar"),  # JSON: Keycloak event details
    ("client_tags", "varchar"),  # Trino client tags, comma-joined: `ai-agent` for agent queries (ADR-0008 s4)
    ("source", "varchar"),  # Trino client source: `cube-rest` for those queries
)
ADDED_COLUMNS = COLUMNS[-2:]  # added after the first release: an existing table gets them by ALTER (ddl)
NAMES = tuple(c for c, _ in COLUMNS)
LOGIN_TYPES = ("LOGIN", "LOGIN_ERROR", "LOGOUT", "CLIENT_LOGIN", "CLIENT_LOGIN_ERROR")
QUEUE_MAX = 10000
MAINTENANCE_INTERVAL_S = 3600.0
SNAPSHOT_RETENTION = "1h"
MAX_PREVIOUS_VERSIONS = 10  # old metadata files kept; Trino deletes the older ones on commit


def log(*a) -> None:
    print(*a, file=sys.stderr, flush=True)


def lit(value) -> str:
    """A Trino literal; the single quote is the only metacharacter of a varchar literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, datetime):
        return "TIMESTAMP '" + value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f") + " UTC'"
    return "'" + str(value).replace("'", "''") + "'"


def parse_time(text: str) -> datetime:
    """ISO instant with up to nanosecond fractions (what Trino sends) to an aware datetime."""
    text = re.sub(r"(\.\d{6})\d+", r"\1", text.replace("Z", "+00:00"))
    return datetime.fromisoformat(text).astimezone(UTC)


def ddl(catalog: str) -> list[str]:
    cols = ", ".join(f'"{n}" {t}' for n, t in COLUMNS)
    return [
        f"CREATE SCHEMA IF NOT EXISTS {catalog}.audit",
        f"CREATE TABLE IF NOT EXISTS {catalog}.audit.{TABLE} ({cols})",
        *(f'ALTER TABLE {catalog}.audit.{TABLE} ADD COLUMN IF NOT EXISTS "{n}" {t}' for n, t in ADDED_COLUMNS),
        f"ALTER TABLE {catalog}.audit.{TABLE} SET PROPERTIES "
        f"delete_after_commit_enabled = true, max_previous_versions = {MAX_PREVIOUS_VERSIONS}",
    ]


def maintenance(catalog: str) -> list[tuple[str, str | None]]:
    """(statement, session property) pairs that shrink the table's metadata without touching a row."""
    alter = f"ALTER TABLE {catalog}.audit.{TABLE} EXECUTE "
    return [
        (
            f"{alter}expire_snapshots(retention_threshold => '{SNAPSHOT_RETENTION}')",
            # Trino refuses less than 7 days unless the session lowers its minimum
            f"{catalog}.expire_snapshots_min_retention={SNAPSHOT_RETENTION}",
        ),
        # Trino's minimum age (7 days) stands: this deletes files, and there is no dry run
        (f"{alter}remove_orphan_files(retention_threshold => '7d')", None),
    ]


def insert_sql(catalog: str, rows: list[dict]) -> str:
    cols = ", ".join(f'"{n}"' for n in NAMES)
    values = ", ".join("(" + ", ".join(lit(r.get(n)) for n in NAMES) + ")" for r in rows)
    return f"INSERT INTO {catalog}.audit.{TABLE} ({cols}) VALUES {values}"


def query_row(event: dict) -> dict | None:
    """One audit row from a Trino QueryCompletedEvent; None for the writer's own statements."""
    ctx, meta = event.get("context", {}), event.get("metadata", {})
    principal = ctx.get("principal") or ctx.get("user")
    if principal == WRITER_USER:
        return None
    user = ctx.get("user") or principal  # not `originalUser`: it equals the effective user (research note 0004 s6)
    tables, masked, filtered = [], False, False
    for t in meta.get("tables", []):
        masks = {c["column"]: c["mask"] for c in t.get("columns", []) if c.get("mask")}
        filters = [f for f in t.get("filters", []) if f]
        masked, filtered = masked or bool(masks), filtered or bool(filters)
        tables.append(
            {
                "table": ".".join(str(t.get(k)) for k in ("catalog", "schema", "table")),
                "columns": [c["column"] for c in t.get("columns", [])],
                "masks": masks,
                "filters": filters,
            }
        )
    for i in event.get("ioMetadata", {}).get("inputs", []):  # columns actually read, when the table list has none
        name = ".".join(str(i.get(k)) for k in ("catalogName", "schema", "table"))
        for t in tables:
            if t["table"] == name and not t["columns"]:
                t["columns"] = list(i.get("columns", []))
    failure = event.get("failureInfo") or {}
    stats = event.get("statistics", {})
    elapsed = stats.get("wallTime")
    return {
        "event_type": "query",
        "event_time": parse_time(event.get("endTime") or event.get("createTime")),
        "principal": principal,
        "user_name": user,
        "agent_account": principal if user != principal else None,
        "query_id": meta.get("queryId"),
        "state": meta.get("queryState"),
        "query": meta.get("query"),
        "tables": json.dumps(tables, sort_keys=True),
        "masked": masked,
        "filtered": filtered,
        "failure": failure.get("failureMessage") or (failure.get("errorCode") or {}).get("name"),
        "elapsed_ms": int(round(elapsed * 1000)) if isinstance(elapsed, (int, float)) else None,
        "client_address": ctx.get("remoteClientAddress"),
        "client_tags": ",".join(sorted(map(str, ctx.get("clientTags") or []))) or None,
        "source": ctx.get("source"),
    }


def login_row(event: dict) -> dict | None:
    """One audit row from a Keycloak event; None for the writer's own client-credentials logins."""
    if event.get("clientId") == "svc-audit-writer":
        return None
    details = event.get("details") or {}
    service = f"service-account-{event['clientId']}" if event.get("type") == "CLIENT_LOGIN" else None
    who = details.get("username") or service
    return {
        "event_type": "login",
        "event_time": datetime.fromtimestamp(event["time"] / 1000, tz=UTC),
        "principal": who or event.get("userId"),
        "user_name": who or event.get("userId"),
        "state": event.get("type"),
        "failure": event.get("error"),
        "client_address": event.get("ipAddress"),
        "client_id": event.get("clientId"),
        "detail": json.dumps(details, sort_keys=True),
    }


class Trino:
    """Minimal Trino REST client (HTTPS, bearer token from Keycloak client credentials)."""

    def __init__(self, base: str, cafile: str, token_fn):
        self.base, self.token_fn = base, token_fn
        self.ctx = ssl.create_default_context(cafile=cafile)

    def run(self, sql: str, timeout: int = 120, session: str | None = None) -> list:
        headers = {"Authorization": f"Bearer {self.token_fn()}", "X-Trino-User": WRITER_USER}
        if session:
            headers["X-Trino-Session"] = session
        req = urllib.request.Request(self.base + "/v1/statement", data=sql.encode(), headers=headers, method="POST")
        rows, deadline = [], time.monotonic() + timeout
        while True:
            with urllib.request.urlopen(req, timeout=30, context=self.ctx) as r:
                body = json.load(r)
            if "error" in body:
                raise RuntimeError(body["error"]["message"])
            rows += body.get("data", [])
            if "nextUri" not in body:
                return rows
            if time.monotonic() > deadline:
                raise TimeoutError(sql[:60])
            req = urllib.request.Request(body["nextUri"], headers=headers)


class TokenSource:
    def __init__(self, url: str, client_id: str, secret: str):
        self.form = urllib.parse.urlencode(
            {"grant_type": "client_credentials", "client_id": client_id, "client_secret": secret}
        ).encode()
        self.url, self.token, self.expires = url, "", 0.0
        self.lock = threading.Lock()

    def __call__(self) -> str:
        with self.lock:
            if time.monotonic() > self.expires:
                with urllib.request.urlopen(urllib.request.Request(self.url, data=self.form), timeout=30) as r:
                    body = json.load(r)
                self.token, self.expires = body["access_token"], time.monotonic() + body.get("expires_in", 60) - 30
            return self.token


class Writer:
    def __init__(self, env):
        self.catalog = env["AUDIT_CATALOG"]
        self.ingest_token = env["AUDIT_INGEST_TOKEN"]
        self.events: queue.Queue = queue.Queue(QUEUE_MAX)
        self.ready = threading.Event()
        secret = env["KEYCLOAK_SVC_AUDIT_WRITER_SECRET"]
        self.tokens = TokenSource(env["KEYCLOAK_TOKEN_URL"], "svc-audit-writer", secret)
        self.trino = Trino(env["TRINO_URL"], env["TRINO_CA"], self.tokens)
        self.kc_events_url = env["KEYCLOAK_EVENTS_URL"]
        self.cursor_ms = 0
        self.seen: set[str] = set()

    def setup(self) -> None:
        delay = 2.0
        while True:
            try:
                for sql in ddl(self.catalog):
                    self.trino.run(sql)
                last = self.trino.run(
                    f"SELECT coalesce(to_unixtime(max(event_time)) * 1000, 0) FROM {self.catalog}.audit.{TABLE} "
                    "WHERE event_type = 'login'"
                )
                self.cursor_ms = int(last[0][0])
                self.ready.set()
                log(f"audit-writer ready: {self.catalog}.audit.{TABLE}, login cursor {self.cursor_ms}")
                return
            except Exception as e:  # Trino or Keycloak not up yet
                log(f"audit-writer setup waiting: {e}")
                time.sleep(delay)
                delay = min(delay * 1.5, 15)

    def flush(self, rows: list[dict]) -> None:
        delay = 1.0
        while rows:
            try:
                self.trino.run(insert_sql(self.catalog, rows))
                return
            except Exception as e:  # keep the batch and retry: an audit row is never dropped silently
                log(f"audit insert failed ({len(rows)} rows), retrying: {e}")
                time.sleep(delay)
                delay = min(delay * 2, 30)

    def maintain(self) -> None:
        """A failure is logged and left to the next round: it must never stop the inserts."""
        for sql, session in maintenance(self.catalog):
            try:
                self.trino.run(sql, timeout=600, session=session)
                log(f"audit maintenance done: {sql}")
            except Exception as e:
                log(f"audit maintenance failed: {sql}: {e}")

    def run_inserts(self) -> None:
        """Inserts and maintenance share this thread, so they never commit to the table at the same time."""
        self.ready.wait()
        due = time.monotonic()
        while True:
            if time.monotonic() >= due:
                self.maintain()
                due = time.monotonic() + MAINTENANCE_INTERVAL_S
            try:
                rows = [self.events.get(timeout=max(0.0, due - time.monotonic()))]
            except queue.Empty:
                continue
            deadline = time.monotonic() + 1.0  # small batches: the demo reads the log seconds after the query
            while len(rows) < 100 and time.monotonic() < deadline:
                try:
                    rows.append(self.events.get(timeout=max(0.0, deadline - time.monotonic())))
                except queue.Empty:
                    break
            self.flush(rows)

    def poll_keycloak(self) -> list[dict]:
        """Login events newer than the cursor, oldest first, each only once."""
        types = "&".join("type=" + t for t in LOGIN_TYPES)
        found, first = [], 0
        while True:
            url = f"{self.kc_events_url}?{types}&first={first}&max=200"
            req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.tokens()}"})
            with urllib.request.urlopen(req, timeout=30) as r:
                page = json.load(r)
            fresh = [e for e in page if e["time"] > self.cursor_ms]
            found += fresh
            if len(page) < 200 or len(fresh) < len(page):
                break
            first += 200
        out = []
        for e in sorted(found, key=lambda e: e["time"]):
            key = json.dumps(e, sort_keys=True)
            if key in self.seen:
                continue
            self.seen.add(key)
            row = login_row(e)
            if row:
                out.append(row)
        if found:
            self.cursor_ms = max(e["time"] for e in found)
            self.seen = {k for k in self.seen if json.loads(k)["time"] >= self.cursor_ms}
        return out

    def run_keycloak(self, interval: float = 5.0) -> None:
        self.ready.wait()
        while True:
            try:
                for row in self.poll_keycloak():
                    self.events.put(row)
            except Exception as e:
                log(f"keycloak events poll failed: {e}")
            time.sleep(interval)

    def accept(self, event: dict) -> bool:
        row = query_row(event)
        if row:
            self.events.put_nowait(row)  # queue.Full -> HTTP 503, the listener retries
        return True


def handler(writer: Writer):
    class H(BaseHTTPRequestHandler):
        def _send(self, code: int, body: bytes = b"") -> None:
            self.send_response(code)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            self._send(200 if self.path == "/health" and writer.ready.is_set() else 503)

        def do_POST(self):
            got = self.headers.get("Authorization", "")
            if not hmac.compare_digest(got.encode(), f"Bearer {writer.ingest_token}".encode()):
                return self._send(401)
            try:
                event = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
                writer.accept(event)
            except queue.Full:
                return self._send(503)
            except (ValueError, KeyError, TypeError) as e:
                log(f"bad event: {e}")
                return self._send(400)
            self._send(202)

        def log_message(self, *args):
            pass

    return H


def main() -> int:
    env = os.environ
    writer = Writer(env)
    server = ThreadingHTTPServer(("0.0.0.0", int(env["AUDIT_WRITER_PORT"])), handler(writer))
    for target in (writer.setup, writer.run_inserts, writer.run_keycloak):
        threading.Thread(target=target, daemon=True).start()
    log(f"audit-writer listening on {env['AUDIT_WRITER_PORT']}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
