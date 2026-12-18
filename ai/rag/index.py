"""`rag-index` one-shot: chunk repo docs and model metadata and write them to pgvector (ADR-0009 s3).

Indexed (metadata only, never data values), each for one kind of question: docs/adr ("why was it built this way"),
docs/runbooks ("how do I run or fix it"), the governance README ("who may see what"), and the dbt schema and snapshot
files ("what does this table or column mean": the text manifest.json carries, always present). The Cube models are not
indexed: the agent reads them live and per persona through the meta tool.
Usage: python -m ai.rag.index
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from pathlib import Path

from langchain_core.documents import Document

CHUNK_CHARS = 1200
# Each source answers one kind of question the chat gets besides the data questions (which go to Cube):
#   docs/adr/*.md              why was it built this way (decisions and their reasons)
#   docs/runbooks/*.md         how do I run, check or fix a piece of the stack
#   governance/README.md       who may see what (personas, masks, row filters, audit)
#   transform/models/**/*.yml, transform/snapshots/*.yml
#                              what a table or column means (the descriptions manifest.json carries; no data values)
# The Cube models (semantic/model) are NOT indexed on purpose: the agent reads them live and per persona through Cube's
# /meta (the meta tool), so an index copy would be redundant, can go stale, and could show a persona members it cannot
# query.
SOURCES = (
    "docs/adr/*.md",
    "docs/runbooks/*.md",
    "governance/README.md",
    "transform/models/**/*.yml",
    "transform/snapshots/*.yml",
)


def chunk(text: str, size: int = CHUNK_CHARS) -> list[str]:
    """Split on blank lines, packing paragraphs up to `size`; an over-long paragraph is cut."""
    chunks, current = [], ""
    for para in re.split(r"\n\s*\n", text):
        para = para.strip()
        if not para:
            continue
        if current and len(current) + len(para) + 2 > size:
            chunks.append(current)
            current = ""
        current = f"{current}\n\n{para}" if current else para
        while len(current) > size:
            chunks.append(current[:size])
            current = current[size:]
    if current:
        chunks.append(current)
    return chunks


def collect(root: Path) -> list[Document]:
    docs: list[Document] = []
    for pattern in SOURCES:
        for path in sorted(root.glob(pattern)):
            rel = path.relative_to(root).as_posix()
            for i, part in enumerate(chunk(path.read_text(errors="replace"))):
                docs.append(Document(page_content=part, metadata={"source": rel, "chunk": i}))
    return docs


def doc_id(d: Document) -> str:
    return hashlib.sha1(f"{d.metadata['source']}#{d.metadata['chunk']}".encode()).hexdigest()


def main() -> int:
    from ai.llm.factory import get_embeddings
    from ai.rag.store import get_store

    root = Path(os.environ.get("REPO_ROOT", "/repo"))
    docs = collect(root)
    if not docs:
        print(f"no documents under {root}", file=sys.stderr)
        return 1
    store = get_store(get_embeddings(), pre_delete=True)  # rebuilt from scratch: the index always matches the repo
    store.add_documents(docs, ids=[doc_id(d) for d in docs])
    print(f"indexed {len(docs)} chunks from {len({d.metadata['source'] for d in docs})} files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
