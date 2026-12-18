"""The three agent tools, built per session so each carries the logged-in persona (ADR-0009 s2)."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from langchain_core.documents import Document
from langchain_core.tools import BaseTool, tool

from ai.agent.cube import CubeClient, CubeError, validate_query
from ai.agent.personas import agent_personas
from ai.agent.redact import pack

MAX_ROWS_TO_MODEL = 50
SNIPPET_CHARS = 700


@dataclass
class Session:
    persona: str
    cube: CubeClient
    retrieve: Callable[[str], list[Document]] = lambda q: []
    queries: list[dict] = field(default_factory=list)  # the validated Cube queries that ran (shown in the UI)
    sources: list[str] = field(default_factory=list)  # documents search_docs returned (cited in the answer)
    _meta: dict | None = None

    def __post_init__(self) -> None:
        if self.persona not in agent_personas():  # the chat refuses the auditor before any token exists
            raise PermissionError(f"persona {self.persona!r} has no chat access")

    def meta(self) -> dict:
        if self._meta is None:
            self._meta = self.cube.meta(self.persona)
        return self._meta


def describe_meta(meta: dict) -> str:
    lines = []
    for cube in meta.get("cubes", []):
        lines.append(f"{cube['name']}: {cube.get('description', '')}".strip())
        for kind in ("measures", "dimensions"):
            for m in cube.get(kind, []):
                lines.append(f"  {kind[:-1]} {m['name']} ({m.get('type')}): {m.get('description', '')}".rstrip(": "))
    return "\n".join(lines)


def make_tools(s: Session) -> list[BaseTool]:
    @tool
    def list_cubes() -> str:
        """List the cubes with their measures and dimensions. Member names look like fct_order_items.revenue."""
        try:
            return describe_meta(s.meta())
        except CubeError as e:
            return f"error: {e}"

    @tool
    def search_docs(question: str) -> str:
        """Search the metric definitions, dbt models, ADRs and runbooks. Cite the source of what you use."""
        docs = s.retrieve(question)
        if not docs:
            return "no documents found"
        out = []
        for d in docs:
            src = d.metadata.get("source", "unknown")
            if src not in s.sources:
                s.sources.append(src)
            out.append(f"[source: {src}]\n{d.page_content[:SNIPPET_CHARS]}")
        return "\n\n".join(out)

    @tool
    def run_query(query: dict) -> str:
        """Run a Cube JSON query: {"measures": ["fct_order_items.revenue"], "dimensions": [...], "filters": [{"member":
        "...", "operator": "equals", "values": ["..."]}], "timeDimensions": [], "order": {}, "limit": 100}.
        Members must come from list_cubes."""
        if isinstance(query, str):  # small models sometimes send the object as a string
            try:
                query = json.loads(query)
            except ValueError:
                pass
        try:
            checked, errors = validate_query(query, s.meta())
            if errors:
                return pack([], "invalid query: " + "; ".join(errors))
            s.queries.append(checked)
            rows = s.cube.load(checked, s.persona).get("data", [])
        except CubeError as e:
            return pack([], str(e))
        return pack(
            rows[:MAX_ROWS_TO_MODEL],
            None if len(rows) <= MAX_ROWS_TO_MODEL else f"showing {MAX_ROWS_TO_MODEL} of {len(rows)} rows",
        )

    return [list_cubes, search_docs, run_query]


def parse_json_tool_call(content: str, names: set[str]) -> dict[str, Any] | None:
    """Fallback when a model answers with a JSON object ({"name": ..., "arguments": {...}}) instead of a tool call."""
    text = content.strip()
    if text.startswith("```"):
        text = text.strip("`").removeprefix("json").strip()
    try:
        obj = json.loads(text)
    except ValueError:
        return None
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("tool")
    args = obj.get("arguments") or obj.get("args") or obj.get("parameters") or {}
    if name not in names or not isinstance(args, dict):
        return None
    return {"name": name, "args": args, "id": "fallback-call", "type": "tool_call"}
