# ADR-0009: LangChain, LangGraph and LangSmith for the M5 agent

- Status: accepted
- Tag: **team** for LangChain and LangGraph (tool swap inside the approved M5 plan, #204). **Executive** for LangSmith tracing
  (2026-12-18): it sends data off the host, so it is opt-in and the ADR records the limits before any code.
- Date: 2026-12-18
- Deciders: Staff Engineer; executive (LangSmith)
- Amends: ADR-0008 s1, s2, s5, s7 (the contracts for identity, audit, Cube, ports and RAM stay as written)

## Context
ADR-0008 had AI2 (#211) hand-roll a `Provider` protocol and an agent loop. Nothing of it exists yet (P6 ships stubs only). The executive
wants the industry-standard stack, less custom code, evals tooling and tracing, and chose LangSmith as the tracing backend.

## Decision

### 1. Models (replaces ADR-0008 s1)
LangChain chat models behind a thin `ai/llm/factory.py` that picks one from env:
- `ChatOllama`, default, `qwen2.5:7b` (instruct), embeddings `OllamaEmbeddings` with `nomic-embed-text`. Ollama stays host-native and outside the budget.
- `ChatAnthropic`, **off**. Enabled only when `ANTHROPIC_API_KEY` is set; mocked in tests; no test or CI step calls it. Paid use is a `decision` issue.
- `GenericFakeChatModel` for unit tests and CI.
No custom `Provider` protocol.

### 2. Agent (replaces ADR-0008 s2)
A LangGraph agent with the same three tools as `@tool` functions: `list_cubes`, `search_docs`, `run_query`. The model writes Cube JSON queries; `run_query`
validates them against `/meta` before they run (contract unchanged; the SQL API is still not used; the agent never talks to Trino). Native tool calls are
the main path (`qwen2.5:7b` 8/10 [V]). A small fallback node parses a JSON object in `content`. The `qwen2.5-coder:3b` fallback model is kept only if that node works.

### 3. RAG (amends ADR-0008 s5)
`langchain-postgres` `PGVector` with `create_extension=False`. `CREATE EXTENSION vector` runs in `scripts/ai_db.sh` as superuser (as merged in P6), not in
`rag-index`, so `rag-index` keeps the least-privilege `rag` role. Same sources, still metadata only.

### 4. Tracing: LangSmith cloud, opt-in (executive, 2026-12-18)
- **Off by default.** Tracing runs only when `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` are both set in `.env`. `make check`, CI and `FakeChatModel` runs never trace.
  `scripts/gen_env.py` adds the two keys empty. The key is user-supplied, free tier; any paid plan is a `decision` issue.
- **Data leaves the host.** A trace holds the question, the prompt, the generated Cube query, tool results and the answer. Tool results are rows the persona
  may see, including masked or hashed PII. Limits:
  1. A LangChain callback redacts tool outputs of `run_query` to row count, member names and the first error, never values, before they reach the tracer
     (`hide_outputs` on that tool, not global, so prompts and answers stay debuggable).
  2. Traces carry persona and `agent` tag, never tokens, JWTs or secrets (a test asserts it).
  3. `make eval-ai` runs trace to a separate LangSmith project, `lakehouse-evals`, chat to `lakehouse-chat`.
  4. `make doctor` warns when tracing is on.
- The local JSON-lines turn log (prompt size, tool calls, Cube query, persona, latency; no values) is always on and does not depend on LangSmith.
- Self-hosted LangSmith needs an enterprise licence, so it is not used. A self-hosted backend (Phoenix) can replace it through OpenTelemetry later.

### 5. Evals (amends ADR-0008 s7)
`ai/evals` keeps the golden set, execution accuracy and the bars (>= 70%, 100% on persona and adversarial cases). It drives the LangGraph agent. CI runs it with the
fake model and recorded responses. Local `make eval-ai` may also upload the run to LangSmith as an experiment when tracing is on.

### 6. Dependencies
`langchain-core`, `langchain-ollama`, `langchain-anthropic`, `langchain-postgres`, `langgraph`, `langsmith`, pinned exactly by AI2 from PyPI. Not the `langchain` umbrella package.

### 7. Open unknowns (owner, fallback)
| Unknown | Owner | Fallback |
|---|---|---|
| `ChatOllama` tool-call parsing for qwen on Ollama 0.40.21 | AI2 (spike first) | JSON fallback node; then ADR-0008's custom loop |
| `PGVector` table layout on pgvector 0.8.7 with the `rag` role | AI2 (spike first) | plain SQL through psycopg |
| Chat container RAM with LangChain imports (limit 1024 MiB) | Q5 | amend the `ai` limits |
| Output redaction holds for every LangSmith run type | AI2, G5 reviews | tracing stays off until a test proves it |

## Alternatives considered
- **Keep the custom loop (ADR-0008):** more code to own, no ecosystem; superseded by the executive's choice.
- **No tracing backend / local logs only:** rejected by the executive.
- **Phoenix or Langfuse self-hosted:** keeps data local, but Langfuse needs several GiB; Phoenix is the later swap path (s4).
- **LangSmith with full outputs:** rejected; PII values would leave the host.

## Consequences
- Tool swap: flag in the next brief. Data egress is opt-in and limited by s4.
- ADR-0008 s1, s2, s5, s7 are amended by this ADR; its s3, s4, s6, s8 and s9 stand.
- AI2 (#211) and AI3 (#212) criteria change; AI2 starts with the two spikes.
- `.env` gains `LANGSMITH_TRACING` and `LANGSMITH_API_KEY` (empty); the stack needs no new container, so the budget is unchanged.
