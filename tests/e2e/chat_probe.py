"""Runs inside the `chat` container (`kubectl exec -i deploy/chat -- python - ...` with this file on stdin), issue #213.

It is the chat's own code path without the browser: the real model (Ollama), the real pgvector retriever and a Cube
client that mints the same agent token. Only `ai.*` is imported, so it needs nothing the image does not have.

    ask <persona> <question>   one agent turn; prints `PROBE {answer, queries, sources, rows}`
    load <persona> <json>      one Cube /load with the agent token, no model; prints `PROBE {status, rows|error}`
    session <persona>          opens a chat session; prints `PROBE {refused: bool, detail}`

Rows are aggregates or already-masked values (Trino is the enforcement point); at most 20 are printed.
"""

from __future__ import annotations

import json
import sys

from ai.agent.cube import CubeClient, CubeError
from ai.agent.graph import ask, new_session


class Recording(CubeClient):
    """Keeps the rows of the last /load that succeeded."""

    rows: list[dict] | None = None

    def load(self, query: dict, persona: str) -> dict:
        body = super().load(query, persona)
        self.rows = body.get("data", [])
        return body


def emit(**fields) -> None:
    print("PROBE " + json.dumps(fields, default=str), flush=True)


def main(argv: list[str]) -> int:
    mode, persona = argv[0], argv[1]
    cube = Recording.from_env()
    if mode == "session":
        try:
            new_session(persona, lambda q: [], cube)
        except PermissionError as e:
            emit(refused=True, detail=str(e))
        else:
            emit(refused=False, detail="a session was opened")
        return 0
    if mode == "load":
        try:
            body = cube.load(json.loads(argv[2]), persona)
        except CubeError as e:
            emit(status="error", error=str(e))
        else:
            emit(status="ok", rows=body.get("data", [])[:20])
        return 0
    from ai.llm.factory import get_chat_model, get_embeddings
    from ai.rag.store import get_store, make_retriever

    retrieve = make_retriever(get_store(get_embeddings()))
    turn = ask(argv[2], new_session(persona, retrieve, cube), get_chat_model())
    emit(
        answer=turn.answer,
        queries=turn.queries,
        sources=turn.sources,
        rows=(cube.rows or [])[:20],
        latency_s=turn.latency_s,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
