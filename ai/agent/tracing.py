"""LangSmith tracing, opt-in only (ADR-0009 s4, executive decision 2026-12-18).

Tracing runs only when LANGSMITH_TRACING=true and LANGSMITH_API_KEY are both set. `configure` installs a process-wide
LangSmith client whose input/output hooks redact `run_query` results, so LangChain's own env-driven tracing is redacted
too. A half-configured env switches tracing off. Chat traces go to `lakehouse-chat`, evals to `lakehouse-evals`.
"""

from __future__ import annotations

import os
from collections.abc import MutableMapping

from ai.agent.redact import redact

CHAT_PROJECT = "lakehouse-chat"
EVALS_PROJECT = "lakehouse-evals"
_FLAGS = ("LANGSMITH_TRACING", "LANGCHAIN_TRACING_V2", "LANGCHAIN_TRACING")


def enabled(env: MutableMapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return env.get("LANGSMITH_TRACING", "").lower() == "true" and bool(env.get("LANGSMITH_API_KEY"))


def configure(project: str = CHAT_PROJECT, env: MutableMapping[str, str] | None = None, client=None) -> bool:
    """Returns True when tracing is on. Call once at start-up, before the first model call."""
    env = os.environ if env is None else env
    if not enabled(env):
        for flag in _FLAGS:
            if flag in env:
                env[flag] = "false"
        return False
    from langsmith import Client, run_trees

    env.setdefault("LANGSMITH_PROJECT", project)
    client = client or Client(api_key=env["LANGSMITH_API_KEY"], hide_inputs=redact, hide_outputs=redact)
    run_trees.configure(client=client, enabled=True, project_name=env["LANGSMITH_PROJECT"])
    return True


def run_metadata(persona: str) -> dict[str, str]:
    """Trace metadata: persona and agent tag, never a token or a secret."""
    return {"persona": persona, "agent": "ai-agent"}
