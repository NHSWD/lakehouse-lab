"""Local JSON-lines turn log, always on (ADR-0009 s4): prompt size, tool calls, query, persona, latency; no values."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

DEFAULT_PATH = "/tmp/chat/turns.jsonl"


def log_turn(entry: dict, path: str | os.PathLike | None = None) -> None:
    target = Path(path or os.environ.get("AI_TURN_LOG", DEFAULT_PATH))
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), **entry}, default=str) + "\n")
    except OSError:
        pass  # logging must never break an answer
