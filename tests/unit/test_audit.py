"""The audit log (issue #149, ADR-0006 s7): event mapping, SQL, the receiver, who may read the table. No Docker."""

import json
import re
import threading
import urllib.error
import urllib.request
from datetime import UTC, datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

from governance import audit_writer as aw
from governance import rules

ROOT = Path(__file__).resolve().parents[2]
REALM = json.loads((ROOT / "deploy" / "config" / "keycloak" / "realm.json").read_text())
RULES = json.loads(rules.RULES_PATH.read_text())
TRINO = ROOT / "deploy" / "config" / "trino"


def first_match(user, schema, table):
    for r in RULES["tables"]:
        if all(re.fullmatch(r[k], v) for k, v in (("user", user), ("schema", schema), ("table", table))):
            return r
    return None


def completed(principal="analyst", user="analyst", state="FINISHED", masks=True):
    event = {
        "metadata": {
            "queryId": "q1",
            "query": "SELECT name FROM lakehouse.silver.customers",
            "queryState": state,
            "tables": [
                {
                    "catalog": "lakehouse",
                    "schema": "silver",
                    "table": "customers",
                    "filters": ["regexp_like(address, 'x')"] if masks else [],
                    "columns": [{"column": "name", "mask": "CAST('****' AS varchar)" if masks else None}],
                }
            ],
        },
        "context": {"principal": principal, "user": user, "originalUser": user, "remoteClientAddress": "10.0.0.2"},
        "statistics": {"wallTime": 0.25},
        "endTime": "2026-12-16T10:24:35.936123456Z",
        "createTime": "2026-12-16T10:24:35.900Z",
    }
    if state == "FAILED":
        event["failureInfo"] = {"failureMessage": "Access Denied", "errorCode": {"name": "PERMISSION_DENIED"}}
    return event


def test_a_query_row_keeps_the_real_caller_and_the_agent():
    row = aw.query_row(completed("ai-agent", "analyst"))
    assert (row["principal"], row["user_name"], row["agent_account"]) == ("ai-agent", "analyst", "ai-agent")
    own = aw.query_row(completed("analyst", "analyst"))
    assert own["agent_account"] is None and own["principal"] == own["user_name"] == "analyst"


def test_a_query_row_flags_masks_and_filters_and_keeps_the_tables():
    row = aw.query_row(completed())
    assert row["masked"] and row["filtered"] and row["state"] == "FINISHED" and row["elapsed_ms"] == 250
    (table,) = json.loads(row["tables"])
    assert table["table"] == "lakehouse.silver.customers" and table["columns"] == ["name"] and table["masks"]
    plain = aw.query_row(completed(masks=False))
    assert not plain["masked"] and not plain["filtered"]
    assert row["event_time"] == datetime(2026, 12, 16, 10, 24, 35, 936123, tzinfo=UTC)


def test_failed_and_denied_queries_are_recorded_with_the_reason():
    row = aw.query_row(completed("data_scientist", "data_scientist", "FAILED"))
    assert row["state"] == "FAILED" and row["failure"] == "Access Denied"


def test_the_writers_own_statements_are_not_audited():
    assert aw.query_row(completed(aw.WRITER_USER, aw.WRITER_USER)) is None
    assert aw.login_row({"type": "CLIENT_LOGIN", "clientId": "svc-audit-writer", "time": 1}) is None


def test_login_rows():
    ok = aw.login_row(
        {"type": "LOGIN", "clientId": "lakehouse-cli", "time": 1797416494000, "details": {"username": "analyst"}}
    )
    assert (ok["event_type"], ok["principal"], ok["state"], ok["client_id"]) == (
        "login",
        "analyst",
        "LOGIN",
        "lakehouse-cli",
    )
    svc = aw.login_row({"type": "CLIENT_LOGIN", "clientId": "svc-dbt", "time": 1, "details": {}})
    assert svc["principal"] == "service-account-svc-dbt"
    bad = aw.login_row(
        {"type": "LOGIN_ERROR", "error": "user_not_found", "clientId": "x", "time": 1, "details": {"username": "u"}}
    )
    assert bad["state"] == "LOGIN_ERROR" and bad["failure"] == "user_not_found"


def test_insert_sql_quotes_every_value():
    row = aw.query_row(completed())
    row["query"] = "SELECT 'x'; DROP TABLE t -- "
    sql = aw.insert_sql("lakehouse", [row])
    assert "'SELECT ''x''; DROP TABLE t -- '" in sql and sql.startswith("INSERT INTO lakehouse.audit.events (")
    assert aw.lit(None) == "NULL" and aw.lit(True) == "true" and aw.lit(5) == "5"
    assert len(re.findall(r'"\w+"', sql.split("VALUES")[0])) == len(aw.COLUMNS)
    assert all(name in sql for name in aw.NAMES)


def test_ddl_creates_the_columns_of_the_row():
    schema, table, *alters, properties = aw.ddl("lakehouse")
    assert "CREATE SCHEMA IF NOT EXISTS lakehouse.audit" in schema
    assert all(f'"{n}" {t}' in table for n, t in aw.COLUMNS)
    # a table made before client_tags and source existed gets them, and a second run changes nothing
    assert [a.split("ADD COLUMN IF NOT EXISTS ")[1] for a in alters] == [f'"{n}" {t}' for n, t in aw.ADDED_COLUMNS]
    assert [n for n, _ in aw.ADDED_COLUMNS] == ["client_tags", "source"]
    # without this Iceberg keeps every old metadata file
    assert "delete_after_commit_enabled = true" in properties


def test_maintenance_expires_snapshots_and_deletes_no_rows():
    (expire, session), (orphans, no_session) = aw.maintenance("lakehouse")
    assert expire == "ALTER TABLE lakehouse.audit.events EXECUTE expire_snapshots(retention_threshold => '1h')"
    assert session == "lakehouse.expire_snapshots_min_retention=1h"
    # orphan removal deletes files: never younger than Trino's 7 day minimum
    assert "remove_orphan_files(retention_threshold => '7d')" in orphans and no_session is None


def test_a_failed_maintenance_statement_does_not_stop_the_next_one():
    ran = []

    class _Trino:
        def run(self, sql, **kwargs):
            ran.append(sql)
            raise RuntimeError("table busy")

    writer = aw.Writer.__new__(aw.Writer)
    writer.catalog, writer.trino = "lakehouse", _Trino()
    writer.maintain()
    assert ran == [sql for sql, _ in aw.maintenance("lakehouse")]


def test_an_agent_query_names_the_persona_svc_cube_and_ai_agent():
    event = completed("service-account-svc-cube", "analyst")
    event["context"] |= {"clientTags": ["ai-agent"], "source": "cube-rest"}
    row = aw.query_row(event)
    assert (row["user_name"], row["principal"], row["client_tags"], row["source"]) == (
        "analyst",
        "service-account-svc-cube",
        "ai-agent",
        "cube-rest",
    )
    assert row["agent_account"] == "service-account-svc-cube"
    assert "'ai-agent'" in aw.insert_sql("lakehouse", [row])
    plain = aw.query_row(completed("service-account-svc-cube", "analyst"))  # a BI query: no tag, no source
    assert plain["client_tags"] is None and plain["source"] is None


class _Writer:
    ingest_token = "s3cret"
    ready = threading.Event()

    def __init__(self):
        self.got = []

    def accept(self, event):
        self.got.append(event)


def _post(port, token, body):
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/", data=body, headers=headers, method="POST")
    try:
        return urllib.request.urlopen(req).status
    except urllib.error.HTTPError as e:
        return e.code


def test_receiver_needs_the_bearer_token_and_a_json_event():
    writer = _Writer()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), aw.handler(writer))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        port = srv.server_port
        assert _post(port, None, b"{}") == 401 and _post(port, "wrong", b"{}") == 401
        assert _post(port, "s3cret", b"not json") == 400
        assert _post(port, "s3cret", b'{"a": 1}') == 202 and writer.got == [{"a": 1}]
        with_port = urllib.request.Request(f"http://127.0.0.1:{port}/health")
        try:
            urllib.request.urlopen(with_port)
            raise AssertionError("not ready yet")
        except urllib.error.HTTPError as e:
            assert e.code == 503
        writer.ready.set()
        assert urllib.request.urlopen(with_port).status == 200
    finally:
        srv.shutdown()


def test_only_the_auditor_reads_the_audit_schema_and_only_the_writer_writes_it():
    for user in ("data_engineer", "analyst", "regional_analyst", "data_scientist", "ai-agent"):
        assert first_match(user, "audit", "events")["privileges"] == [], user
    for user in ("service-account-svc-dbt", "service-account-svc-dagster", "service-account-svc-e2e", "nobody"):
        rule = first_match(user, "audit", "events")
        assert rule is None or rule["privileges"] == [], user
    assert first_match("auditor", "audit", "events")["privileges"] == ["SELECT"]
    assert first_match("auditor", "audit", "events$files")["privileges"] == []  # metadata tables bypass nothing here
    assert "OWNERSHIP" in first_match(rules.SVC_AUDIT, "audit", "events")["privileges"]
    assert first_match(rules.SVC_AUDIT, "silver", "customers") is None


def test_audit_schema_has_one_owner():
    first = next(r for r in RULES["schemas"] if re.fullmatch(r["user"], "data_engineer") and r["schema"] == "audit")
    assert first["owner"] is False
    assert next(r for r in RULES["schemas"] if re.fullmatch(r["user"], rules.SVC_AUDIT))["schema"] == "audit"


def test_realm_records_logins_and_the_writer_can_read_them():
    assert (
        REALM["eventsEnabled"] and "LOGIN" in REALM["enabledEventTypes"] and "LOGIN_ERROR" in REALM["enabledEventTypes"]
    )
    client = next(c for c in REALM["clients"] if c["clientId"] == "svc-audit-writer")
    assert client["serviceAccountsEnabled"] and client["secret"] == "${KEYCLOAK_SVC_AUDIT_WRITER_SECRET}"
    assert "kc-admin-api" in client["defaultClientScopes"]  # Keycloak 26.8 rejects admin calls without it
    assert any(m["config"]["included.client.audience"] == "trino" for m in client["protocolMappers"])
    user = next(u for u in REALM["users"] if u["username"] == rules.SVC_AUDIT)
    assert user["clientRoles"] == {"realm-management": ["view-events"]}  # read events, nothing more


def test_trino_posts_completed_queries_to_the_writer():
    assert (
        "event-listener.config-files=/etc/trino/http-event-listener.properties"
        in (TRINO / "config.properties").read_text()
    )
    props = (TRINO / "http-event-listener.properties").read_text()
    assert "http-event-listener.log-completed=true" in props and "event-listener.name=http" in props
    assert "audit-writer:${ENV:CPORT_AUDIT_WRITER}" in props and "Bearer ${ENV:AUDIT_INGEST_TOKEN}" in props
