"""PGVector store for the `rag` role. scripts/ai_db.sh creates the extension, never this code."""

from __future__ import annotations

import os
from collections.abc import Mapping

from langchain_core.documents import Document
from sqlalchemy.engine import URL

COLLECTION = "lakehouse_docs"


def connection_url(env: Mapping[str, str] | None = None) -> URL:
    env = os.environ if env is None else env
    return URL.create(
        "postgresql+psycopg",
        username="rag",
        password=env["RAG_DB_PASSWORD"],
        host=env.get("RAG_DB_HOST", "postgres"),
        port=int(env["CPORT_POSTGRES"]),
        database="rag",
    )


def get_store(embeddings, env: Mapping[str, str] | None = None, pre_delete: bool = False):
    from langchain_postgres import PGVector

    return PGVector(
        embeddings=embeddings,
        collection_name=COLLECTION,
        connection=connection_url(env).render_as_string(hide_password=False),
        create_extension=False,
        use_jsonb=True,
        pre_delete_collection=pre_delete,
    )


def make_retriever(store, k: int = 4):
    def retrieve(question: str) -> list[Document]:
        return store.similarity_search(question, k=k)

    return retrieve
