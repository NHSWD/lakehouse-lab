"""Redaction of `run_query` results before they reach a tracer (ADR-0009 s4).

`run_query` returns `ROWS_MARK + json`. The model reads the rows; a tracer only ever sees row count, member names and
the first error, because the LangSmith client the process uses (see tracing.py) passes every run input and
output through
`redact`. Only that tool is hidden: prompts and answers stay readable.
"""

from __future__ import annotations

import json
from typing import Any

from langchain_core.messages import BaseMessage

ROWS_MARK = "<<cube-result>>"


def pack(rows: list[dict], error: str | None = None) -> str:
    return ROWS_MARK + json.dumps({"rows": rows, "error": error}, default=str)


def summarise(text: str) -> str:
    """Row count, member names and the first error of a packed result; never a value."""
    try:
        data = json.loads(text[len(ROWS_MARK) :])
    except ValueError:
        return "[run_query result redacted]"
    rows = data.get("rows") or []
    names = sorted({k for r in rows if isinstance(r, dict) for k in r})
    out: dict[str, Any] = {"row_count": len(rows), "members": names}
    if data.get("error"):
        out["error"] = str(data["error"])[:200]
    return "[run_query result redacted] " + json.dumps(out)


def redact(value: Any) -> Any:
    if isinstance(value, str):
        return summarise(value) if value.startswith(ROWS_MARK) else value
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, BaseMessage):  # LangChain hands the tracer message objects, not only dicts
        return value.model_copy(update={"content": redact(value.content)})
    if hasattr(value, "model_dump"):  # other pydantic objects (generations, tool outputs): walk their plain form
        return redact(value.model_dump())
    return value
