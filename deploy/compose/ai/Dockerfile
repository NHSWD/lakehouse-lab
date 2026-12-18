# `ai` profile image (ADR-0008 s6): chat (Streamlit with OIDC) and the rag-index one-shot. Build context: this directory.
# The application code (apps/chat, ai/) is added by AI2; until then the two stubs below keep the profile bootable.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
RUN pip install --no-cache-dir "streamlit[auth]==1.68.0" "psycopg[binary]==3.3.10"
WORKDIR /app
COPY chat_stub.py rag_index_stub.py /app/
RUN useradd --system --uid 10001 app
USER app
