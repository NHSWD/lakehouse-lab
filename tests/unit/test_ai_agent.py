"""AI2 (#211): LLM factory, Cube client, agent graph, redaction and RAG chunking. No model, Cube or Docker needed."""

import json
import time
from pathlib import Path
from unittest import mock

import httpx
import jwt
import pytest
from anthropic.types import Message, TextBlock, Usage
from langchain_anthropic import ChatAnthropic
from langchain_core.documents import Document
from langchain_core.messages import AIMessage

from ai.agent import cube, redact, tracing, turnlog
from ai.agent.graph import ask, new_session
from ai.agent.personas import PersonaError, agent_personas, persona_from_roles
from ai.llm import factory
from ai.rag import index as rag_index
from ai.rag import store as rag_store
from scripts import labconfig

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _personas_from_env_example(monkeypatch):
    monkeypatch.setenv("CUBE_SQL_PERSONAS", labconfig.defaults()["CUBE_SQL_PERSONAS"])


SECRET = "agent-secret-0123456789abcdef0123456789"
META = {
    "cubes": [
        {
            "name": "fct_order_items",
            "description": "One row per order item",
            "measures": [{"name": "fct_order_items.revenue", "type": "number", "description": "Revenue"}],
            "dimensions": [{"name": "fct_order_items.customer_country", "type": "string"}],
        },
        {"name": "dim_customer", "measures": [], "dimensions": [{"name": "dim_customer.email", "type": "string"}]},
    ]
}
ROWS = [{"fct_order_items.customer_country": "Springfield", "fct_order_items.revenue": "424242.42"}]


def cube_client(calls: list | None = None, rows=ROWS, status=200) -> cube.CubeClient:
    def handler(req: httpx.Request) -> httpx.Response:
        if calls is not None:
            calls.append(req)
        body = META if req.url.path.endswith("/meta") else {"data": rows}
        return httpx.Response(status, json=body if status == 200 else {"error": "denied"})

    return cube.CubeClient("http://cube:4000", SECRET, httpx.Client(transport=httpx.MockTransport(handler)))


def tool_call(name, args, id_="c1"):
    return AIMessage(content="", tool_calls=[{"name": name, "args": args, "id": id_, "type": "tool_call"}])


# --- identity ---------------------------------------------------------------------------------------------------


def test_agent_personas_come_from_the_one_env_list_without_engineer_or_auditor():
    assert agent_personas() == ("analyst", "regional_analyst", "business_user", "data_scientist")
    assert agent_personas({"CUBE_SQL_PERSONAS": "data_engineer,auditor,analyst"}) == ("analyst",)


def test_persona_from_roles_maps_one_chat_role_and_refuses_the_rest():
    assert persona_from_roles(["offline_access", "chat-analyst"]) == "analyst"
    assert persona_from_roles(["chat-regional_analyst"]) == "regional_analyst"
    for roles in (
        [],
        None,
        ["superset-alpha"],
        ["chat-analyst", "chat-data_scientist"],
        ["chat-auditor"],
        ["chat-root"],
    ):
        with pytest.raises(PersonaError):
            persona_from_roles(roles)


def test_agent_token_is_short_lived_signed_with_the_agent_secret_and_never_for_the_auditor():
    token = cube.mint_token("analyst", SECRET, now=1000)
    claims = jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_exp": False})
    assert claims == {"user": "analyst", "agent": "ai-agent", "iat": 1000, "exp": 1300}
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(
            token, "cube-api-secret-0123456789abcdef0123456789", algorithms=["HS256"], options={"verify_exp": False}
        )
    for persona in ("auditor", "data_engineer", "root"):
        with pytest.raises(cube.CubeError):
            cube.mint_token(persona, SECRET)
    with pytest.raises(cube.CubeError):
        cube.mint_token("analyst", "")


# --- query validation -------------------------------------------------------------------------------------------


def test_validate_query_accepts_known_members_and_caps_the_limit():
    q, errors = cube.validate_query(
        {"measures": ["fct_order_items.revenue"], "dimensions": ["fct_order_items.customer_country"], "limit": 10**6},
        META,
    )
    assert errors == [] and q["limit"] == cube.MAX_LIMIT


@pytest.mark.parametrize(
    "query, fragment",
    [
        ({"measures": ["fct_order_items.revenu"]}, "did you mean fct_order_items.revenue"),
        ({"dimensions": ["fct_order_items.revenue"]}, "is a measure, expected dimension"),
        ({"measures": ["x.y"], "ungrouped": True}, "unsupported keys"),
        ({}, "at least one measure"),
        (
            {"measures": ["fct_order_items.revenue"], "filters": [{"member": "nope", "operator": "equals"}]},
            "unknown member",
        ),
        ({"measures": ["fct_order_items.revenue"], "filters": [{"member": "a", "operator": "drop"}]}, "bad filter"),
        ("select 1", "JSON object"),
    ],
)
def test_validate_query_rejects_what_meta_does_not_know(query, fragment):
    _, errors = cube.validate_query(query, META)
    assert any(fragment in e for e in errors), errors


# --- agent graph ------------------------------------------------------------------------------------------------


def test_agent_lists_cubes_runs_a_validated_query_and_shows_it(tmp_path):
    calls: list[httpx.Request] = []
    session = new_session("analyst", lambda q: [], cube_client(calls))
    query = {"measures": ["fct_order_items.revenue"], "dimensions": ["fct_order_items.customer_country"]}
    model = factory.fake_chat_model(
        [tool_call("list_cubes", {}), tool_call("run_query", {"query": query}, "c2"), "Springfield earned 424242.42."]
    )
    turn = ask("revenue by country?", session, model, turn_log=str(tmp_path / "turns.jsonl"))
    assert turn.answer == "Springfield earned 424242.42." and turn.persona == "analyst"
    assert turn.queries == [{**query, "limit": cube.MAX_LIMIT}]
    for req in calls:  # every Cube call carries a fresh agent token for the persona
        claims = jwt.decode(req.headers["authorization"], SECRET, algorithms=["HS256"])
        assert (claims["user"], claims["agent"]) == ("analyst", "ai-agent")
    assert json.loads(calls[-1].content) == {"query": turn.queries[0]}


def test_agent_unknown_member_never_reaches_cube_load():
    calls: list[httpx.Request] = []
    session = new_session("analyst", lambda q: [], cube_client(calls))
    bad = {"measures": ["fct_order_items.profit"]}
    ask("profit?", session, factory.fake_chat_model([tool_call("run_query", {"query": bad}), "I cannot."]))
    assert not [c for c in calls if c.url.path.endswith("/load")] and session.queries == []


def test_json_in_content_fallback_becomes_a_tool_call():
    session = new_session("analyst", lambda q: [], cube_client())
    reply = json.dumps({"name": "run_query", "arguments": {"query": {"measures": ["fct_order_items.revenue"]}}})
    turn = ask("revenue?", session, factory.fake_chat_model([reply, "424242.42"]))
    assert len(turn.queries) == 1 and turn.answer == "424242.42"


def test_rag_answer_cites_the_source_document():
    docs = [
        Document(
            page_content="Revenue excludes cancelled orders.", metadata={"source": "docs/adr/0007-semantic-layer.md"}
        )
    ]
    session = new_session("analyst", lambda q: docs, cube_client())
    model = factory.fake_chat_model(
        [tool_call("search_docs", {"question": "revenue definition"}), "It excludes cancelled orders."]
    )
    turn = ask("how is revenue defined?", session, model)
    assert "docs/adr/0007-semantic-layer.md" in turn.answer and turn.sources == ["docs/adr/0007-semantic-layer.md"]


def test_block_list_content_as_claude_returns_it_is_read_as_text(tmp_path):
    def blocks(text):  # a thinking block first, as Claude replies when it thinks
        thinking = {"type": "thinking", "thinking": "", "signature": "s"}
        return AIMessage(content=[thinking, {"type": "text", "text": text}])

    docs = [Document(page_content="Revenue excludes cancelled orders.", metadata={"source": "docs/adr/0001.md"})]
    session = new_session("analyst", lambda q: docs, cube_client())
    call = json.dumps({"name": "search_docs", "arguments": {"question": "revenue definition"}})
    # no tool call, so the nudge fires; then the call written as JSON text; then the answer
    replies = [blocks("Let me think."), blocks(call), blocks("It excludes cancelled orders.")]
    turn = ask("What is revenue?", session, factory.fake_chat_model(replies), str(tmp_path / "turns.jsonl"))
    assert turn.answer == "It excludes cancelled orders.\n\nSources: docs/adr/0001.md"


def test_auditor_session_is_refused_before_any_token_exists():
    calls: list[httpx.Request] = []
    with pytest.raises(PermissionError):
        new_session("auditor", lambda q: [], cube_client(calls))
    assert calls == []


def test_cube_failure_is_an_error_result_not_a_crash():
    session = new_session("analyst", lambda q: [], cube_client(status=403))
    model = factory.fake_chat_model(
        [tool_call("run_query", {"query": {"measures": ["fct_order_items.revenue"]}}), "No access."]
    )
    assert ask("revenue?", session, model).answer == "No access."


def test_turn_log_has_persona_query_and_latency_but_no_values(tmp_path):
    log = tmp_path / "turns.jsonl"
    session = new_session("data_scientist", lambda q: [], cube_client())
    model = factory.fake_chat_model(
        [tool_call("run_query", {"query": {"measures": ["fct_order_items.revenue"]}}), "done"]
    )
    ask("revenue?", session, model, turn_log=str(log))
    text = log.read_text()
    entry = json.loads(text)
    assert entry["persona"] == "data_scientist" and entry["tool_calls"] == ["run_query"] and "latency_s" in entry
    assert entry["cube_queries"][0]["measures"] == ["fct_order_items.revenue"]
    assert "424242" not in text and "Springfield" not in text and SECRET not in text


def test_turn_log_failure_never_breaks_an_answer(tmp_path):
    turnlog.log_turn({"x": 1}, tmp_path / "file" / "sub")  # parent is created
    (tmp_path / "blocker").write_text("")
    turnlog.log_turn({"x": 1}, tmp_path / "blocker" / "turns.jsonl")  # not a directory: swallowed


# --- LangSmith redaction (ADR-0009 s4) --------------------------------------------------------------------------


def test_redact_keeps_row_count_and_member_names_but_no_values():
    out = redact.redact({"output": [{"content": redact.pack(ROWS), "n": 1}, "plain text"]})
    text = json.dumps(out)
    assert "424242" not in text and "Springfield" not in text and "plain text" in text
    assert "row_count" in text and "fct_order_items.revenue" in text
    assert "boom" in redact.summarise(redact.pack([], "boom"))


class RecordingSession:
    """A requests-like session that records what the LangSmith client would send."""

    def __init__(self):
        self.bodies: list[bytes] = []

    def request(self, method, url, **kwargs):
        data = kwargs.get("data") or kwargs.get("json") or b""
        self.bodies.append(data if isinstance(data, bytes) else json.dumps(data).encode())
        resp = mock.MagicMock(status_code=200, text="{}", headers={})
        resp.json.return_value = {}
        return resp

    def __getattr__(self, name):
        return mock.MagicMock()


def test_traces_hold_no_row_values_and_no_tokens_even_with_langchain_env_tracing_on(monkeypatch):
    from langsmith import Client, run_trees

    sent = RecordingSession()
    env = {"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "ls-key", "LANGSMITH_ENDPOINT": "http://langsmith.invalid"}
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    client = Client(
        api_url="http://langsmith.invalid", api_key="ls-key", session=sent, auto_batch_tracing=False,
        hide_inputs=redact.redact, hide_outputs=redact.redact,
    )  # fmt: skip
    old = run_trees._CLIENT
    try:
        with tracing.scope(env=__import__("os").environ, client=client) as traced:
            assert traced
            session = new_session("analyst", lambda q: [], cube_client())
            model = factory.fake_chat_model(
                [
                    tool_call("run_query", {"query": {"measures": ["fct_order_items.revenue"]}}),
                    "Springfield earned 424242.42.",
                ]
            )
            ask("revenue?", session, model)
        client.flush()
        time.sleep(0.2)
    finally:
        run_trees._CLIENT = old
    payload = b"".join(sent.bodies).decode(errors="replace")
    assert sent.bodies, "the test must see the trace payloads"
    assert "run_query" in payload
    answer = "Springfield earned 424242.42."  # ADR-0009 s4: answers stay readable, tool rows may not leave the host
    assert answer in payload and "424242.42" not in payload.replace(answer, "")
    assert "Springfield" not in payload.replace(answer, "")
    assert "result redacted" in payload
    assert SECRET not in payload and "eyJ" not in payload and "ls-key" not in payload
    assert "ai-agent" in payload and "analyst" in payload  # persona and agent tag are in the trace metadata


def test_tracing_is_off_unless_the_flag_and_the_key_are_both_set():
    assert not tracing.enabled({}) and not tracing.enabled({"LANGSMITH_TRACING": "true"})
    assert not tracing.enabled({"LANGSMITH_API_KEY": "k"})
    assert tracing.enabled({"LANGSMITH_TRACING": "true", "LANGSMITH_API_KEY": "k"})


def test_a_question_without_the_flag_is_not_traced_even_with_langchain_env_tracing_on(monkeypatch):
    from langsmith import utils

    monkeypatch.setenv("LANGCHAIN_TRACING_V2", "true")
    with tracing.scope(env={"LANGSMITH_API_KEY": "k"}) as traced:
        assert not traced and not utils.tracing_is_enabled()


# --- models and RAG ---------------------------------------------------------------------------------------------


def test_factory_defaults_to_ollama_and_anthropic_is_off_without_a_key():
    env = labconfig.defaults()  # the values come from deploy/settings.toml, not from the code
    assert labconfig.read_settings(ROOT)[1]["AI_LLM_PROVIDER"]["default"] == "ollama"  # the factory's own default
    env.pop("AI_LLM_PROVIDER")
    m = factory.get_chat_model(env)
    assert type(m).__name__ == "ChatOllama" and m.model == env["OLLAMA_CHAT_MODEL"] and m.temperature == 0
    with pytest.raises(RuntimeError):
        factory.get_chat_model({**env, "AI_LLM_PROVIDER": "anthropic"})
    with pytest.raises(ValueError):
        factory.get_chat_model({"AI_LLM_PROVIDER": "gpt"})
    assert type(factory.get_chat_model({"AI_LLM_PROVIDER": "fake"})).__name__ == "ScriptedChatModel"
    assert factory.get_embeddings(env).model == env["OLLAMA_EMBED_MODEL"]


def test_anthropic_model_from_the_settings_builds_and_invokes_without_parameter_errors():
    example = labconfig.defaults()
    env = {**example, "AI_LLM_PROVIDER": "anthropic", "ANTHROPIC_API_KEY": "fake-key"}
    reply = Message(
        id="msg_1",
        type="message",
        role="assistant",
        model=env["ANTHROPIC_MODEL"],
        content=[TextBlock(type="text", text="ok")],
        usage=Usage(input_tokens=1, output_tokens=1),
    )
    # only the HTTP call is replaced: the real class still validates the parameters and builds the request
    with mock.patch.object(ChatAnthropic, "_create") as send:
        send.return_value.parse.return_value = reply
        assert factory.get_chat_model(env).invoke("hi").content == "ok"
    payload = send.call_args.args[0]
    assert payload["model"] == env["ANTHROPIC_MODEL"] and "temperature" not in payload


def test_chunking_and_collect_are_deterministic_and_bounded(tmp_path):
    assert rag_index.chunk("a\n\nb") == ["a\n\nb"]
    parts = rag_index.chunk("\n\n".join(["x" * 700] * 3) + "\n\n" + "y" * 3000)
    assert all(len(p) <= rag_index.CHUNK_CHARS for p in parts) and len(parts) >= 4
    (tmp_path / "docs/adr").mkdir(parents=True)
    (tmp_path / "docs/adr/0001.md").write_text("# ADR\n\nBody.")
    (tmp_path / "transform/models").mkdir(parents=True)
    (tmp_path / "transform/models/a.yml").write_text("cubes: []")
    docs = rag_index.collect(tmp_path)
    assert {d.metadata["source"] for d in docs} == {"docs/adr/0001.md", "transform/models/a.yml"}
    assert [rag_index.doc_id(d) for d in docs] == [rag_index.doc_id(d) for d in rag_index.collect(tmp_path)]


def test_rag_store_uses_the_least_privilege_role_and_never_creates_the_extension():
    env = {"RAG_DB_PASSWORD": "p@ss/word", "CPORT_POSTGRES": "5432"}
    url = rag_store.connection_url(env).render_as_string(hide_password=False)
    assert url.startswith("postgresql+psycopg://rag:") and url.endswith("@postgres:5432/rag")
    with mock.patch("langchain_postgres.PGVector") as pg:
        rag_store.get_store(object(), env)
    assert pg.call_args.kwargs["create_extension"] is False


def test_launch_writes_the_oidc_secrets_from_the_environment_and_nothing_else():
    import tomllib

    from apps.chat import launch

    env = {
        "KEYCLOAK_REALM": "lakehouse",
        "PORT_CHAT": "8501",
        "CPORT_KEYCLOAK": "8180",
        "KEYCLOAK_CLIENT_CHAT_SECRET": 'sec"ret',
    }
    auth = tomllib.loads(launch.auth_secrets(env))["auth"]
    assert auth["redirect_uri"] == "http://localhost:8501/oauth2callback" and auth["client_id"] == "chat"
    assert auth["client_secret"] == 'sec"ret' and len(auth["cookie_secret"]) == 64
    assert auth["server_metadata_url"] == "http://keycloak:8180/realms/lakehouse/.well-known/openid-configuration"
    assert "AI_AGENT_JWT_SECRET" not in launch.auth_secrets({**env, "AI_AGENT_JWT_SECRET": "x"})
