"""Placeholder rag-index one-shot (P6): checks that pgvector works, then exits 0. AI2 replaces it."""

import os

import psycopg

with psycopg.connect(
    host="postgres",
    port=int(os.environ["CPORT_POSTGRES"]),
    user="rag",
    password=os.environ["RAG_DB_PASSWORD"],
    dbname="rag",
    connect_timeout=10,
) as conn:
    row = conn.execute("SELECT extversion FROM pg_extension WHERE extname = 'vector'").fetchone()
    if row is None:
        raise SystemExit("the vector extension is missing: run scripts/ai_db.sh (make up does)")
    conn.execute("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector")
    print(f"pgvector {row[0]} ready")
