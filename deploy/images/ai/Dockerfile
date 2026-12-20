# `ai` profile image (ADR-0008 s6, ADR-0009 s6): chat (Streamlit with OIDC) and the rag-index one-shot. Build context: this directory.
# The application code (apps/chat, ai/) is shipped as ConfigMaps by scripts/k8s.py, so a code change needs `make up` and no rebuild.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /app
ENV PYTHONPATH=/app
RUN useradd --system --uid 10001 app
USER app
