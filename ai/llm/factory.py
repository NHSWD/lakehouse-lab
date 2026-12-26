"""Pick the chat model and the embeddings from the environment (ADR-0009 s1). No custom provider protocol.

The `AI_LLM_PROVIDER` flag (ADR-0018, see featureflags): `ollama` (default, host-native), `anthropic` (off: needs
ANTHROPIC_API_KEY, paid use is a `decision` issue) or `fake` (unit tests and CI).
Model names and the Ollama URL have no defaults here: they come from .env (see .env.example; the chart passes them).
Heavy imports are lazy so the chat container only loads what it uses.
"""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping
from typing import Any

from langchain_core.language_models import BaseChatModel
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, BaseMessage

import featureflags

NUM_CTX = 8192


class ScriptedChatModel(GenericFakeChatModel):
    """GenericFakeChatModel that accepts `bind_tools`, so the agent graph runs unchanged on recorded replies."""

    def bind_tools(self, tools: Any, **kwargs: Any) -> ScriptedChatModel:
        return self


def fake_chat_model(replies: Iterable[BaseMessage | str]) -> ScriptedChatModel:
    """A model that returns `replies` in order (AIMessage with tool_calls, or plain text)."""
    return ScriptedChatModel(
        messages=iter([r if isinstance(r, BaseMessage) else AIMessage(content=r) for r in replies])
    )


def get_chat_model(env: Mapping[str, str] | None = None) -> BaseChatModel:
    env = os.environ if env is None else env
    provider = featureflags.provider(env)
    if provider == "ollama":
        from langchain_ollama import ChatOllama

        return ChatOllama(
            model=env["OLLAMA_CHAT_MODEL"],
            base_url=env["OLLAMA_URL"],
            temperature=0,
            num_ctx=NUM_CTX,
            keep_alive="5m",
        )
    if provider == "anthropic":
        if not env.get("ANTHROPIC_API_KEY"):
            raise RuntimeError(
                "AI_LLM_PROVIDER=anthropic needs ANTHROPIC_API_KEY (paid use is a decision issue, ADR-0009 s1)"
            )
        from langchain_anthropic import ChatAnthropic

        # no temperature: current Claude models reject a non-default value
        return ChatAnthropic(model=env["ANTHROPIC_MODEL"])
    if provider == "fake":
        return fake_chat_model(["fake model: no scripted reply"])
    raise ValueError(f"unknown AI_LLM_PROVIDER: {provider!r}")


def get_embeddings(env: Mapping[str, str] | None = None):
    """Embeddings always come from Ollama (nomic-embed-text, 768 dimensions)."""
    env = os.environ if env is None else env
    from langchain_ollama import OllamaEmbeddings

    return OllamaEmbeddings(model=env["OLLAMA_EMBED_MODEL"], base_url=env["OLLAMA_URL"])
