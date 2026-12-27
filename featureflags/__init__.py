"""The three flags the services read while they run (ADR-0018). The one module that knows the flag product.

Flipt alone decides them: it is asked through OpenFeature at `FLIPT_URL`, every time, so a change in its UI needs no
restart. The environment is not read and there is no default: when Flipt cannot be read, `FlagsUnavailable` is raised.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from functools import lru_cache

TIMEOUT_SECONDS = 2.0


@lru_cache
def _client(url: str, namespace: str):
    from openfeature import api
    from openfeature.contrib.provider.ofrep import OFREPProvider

    headers = {"X-Flipt-Namespace": namespace}
    api.set_provider(OFREPProvider(url, headers_factory=lambda: headers, timeout=TIMEOUT_SECONDS), domain=namespace)
    return api.get_client(namespace)


class FlagsUnavailable(RuntimeError):
    """Flipt could not be read, so nothing is decided."""


def _read(env: Mapping[str, str] | None, namespace: str, flag: str, kind: type):
    env = os.environ if env is None else env
    url = env.get("FLIPT_URL")
    if not url:
        raise FlagsUnavailable(f"cannot read flag {namespace}/{flag}: FLIPT_URL is not set, no Flipt to ask")
    from openfeature.evaluation_context import EvaluationContext

    client = _client(url, namespace)
    get = client.get_boolean_details if kind is bool else client.get_string_details
    details = get(flag, kind(), EvaluationContext(targeting_key="lab"))
    why = f"{details.error_code} {details.error_message}" if details.error_code else ""
    # a boolean flag's switch is its value; a variant flag that is disabled or has no default variant has none
    if not why and kind is str and (details.reason == "DISABLED" or not details.value):
        why = "it is disabled or has no default variant"
    if why:
        raise FlagsUnavailable(f"cannot read flag {namespace}/{flag} from Flipt at {url}: {why}")
    return details.value


def provider(env: Mapping[str, str] | None = None) -> str:
    return _read(env, "ai", "AI_LLM_PROVIDER", str).lower()


def tracing(env: Mapping[str, str] | None = None) -> bool:
    return _read(env, "ai", "LANGSMITH_TRACING", bool) is True


def dlt_telemetry(env: Mapping[str, str] | None = None) -> bool:
    return _read(env, "pipelines", "RUNTIME__DLTHUB_TELEMETRY", bool) is True
