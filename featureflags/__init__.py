"""The three flags the services read while they run (ADR-0018). The one module that knows the flag product.

A value set in the environment wins (CI and host runs). Otherwise Flipt is asked through OpenFeature at `FLIPT_URL`,
every time, so a change in its UI needs no restart. Without `FLIPT_URL`, or when Flipt cannot be reached, the answer is
the safe one: provider `ollama`, tracing off, telemetry off.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache

PROVIDERS = ("ollama", "anthropic", "fake")
TIMEOUT_SECONDS = 2.0


@lru_cache
def _client(url: str, namespace: str):
    from openfeature import api
    from openfeature.contrib.provider.ofrep import OFREPProvider

    headers = {"X-Flipt-Namespace": namespace}
    api.set_provider(OFREPProvider(url, headers_factory=lambda: headers, timeout=TIMEOUT_SECONDS), domain=namespace)
    return api.get_client(namespace)


def _evaluate(env: Mapping[str, str], namespace: str, flag: str, default):
    url = env.get("FLIPT_URL")
    if not url:
        return default
    from openfeature.evaluation_context import EvaluationContext

    client = _client(url, namespace)
    get = client.get_boolean_value if isinstance(default, bool) else client.get_string_value
    return get(flag, default, EvaluationContext(targeting_key="lab"))


def provider(env: Mapping[str, str] | None = None) -> str:
    env = os.environ if env is None else env
    if explicit := env.get("AI_LLM_PROVIDER"):
        return explicit.lower()
    value = _evaluate(env, "ai", "AI_LLM_PROVIDER", "ollama")
    return value if value in PROVIDERS else "ollama"


def _switch(env: Mapping[str, str] | None, namespace: str, flag: str) -> bool:
    env = os.environ if env is None else env
    if explicit := env.get(flag):
        return explicit.lower() == "true"
    return _evaluate(env, namespace, flag, False) is True


def tracing(env: Mapping[str, str] | None = None) -> bool:
    return _switch(env, "ai", "LANGSMITH_TRACING")


def dlt_telemetry(env: Mapping[str, str] | None = None) -> bool:
    return _switch(env, "pipelines", "RUNTIME__DLTHUB_TELEMETRY")
