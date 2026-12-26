"""LangSmith tracing, opt-in only (ADR-0009 s4, executive decision 2026-12-18).

A question is traced only when the LANGSMITH_TRACING flag is on (ADR-0018, read each time) and LANGSMITH_API_KEY is
set. `scope` wraps it: inside, tracing uses a LangSmith client whose input/output hooks redact `run_query` results;
when off, tracing is disabled whatever else the environment says. Chat traces go to `lakehouse-chat`, evals to
`lakehouse-evals`.
"""

from __future__ import annotations

import os
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from functools import lru_cache

import featureflags
from ai.agent.redact import redact

CHAT_PROJECT = "lakehouse-chat"
EVALS_PROJECT = "lakehouse-evals"


def enabled(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return bool(env.get("LANGSMITH_API_KEY")) and featureflags.tracing(env)


@lru_cache
def _redacting_client(api_key: str):
    from langsmith import Client

    return Client(api_key=api_key, hide_inputs=redact, hide_outputs=redact)


@contextmanager
def scope(project: str = CHAT_PROJECT, env: Mapping[str, str] | None = None, client=None) -> Iterator[bool]:
    """Yields True when what runs inside is traced."""
    from langsmith import run_trees
    from langsmith.run_helpers import tracing_context

    env = os.environ if env is None else env
    if not enabled(env):
        with tracing_context(enabled=False):
            yield False
        return
    client = client or _redacting_client(env["LANGSMITH_API_KEY"])
    name = env.get("LANGSMITH_PROJECT") or project
    run_trees.configure(client=client, project_name=name)  # anything that asks for the default client redacts too
    with tracing_context(enabled=True, client=client, project_name=name):
        yield True


def run_metadata(persona: str) -> dict[str, str]:
    """Trace metadata: persona and agent tag, never a token or a secret."""
    return {"persona": persona, "agent": "ai-agent"}
