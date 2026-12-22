# `ai` profile image (ADR-0008 s6, ADR-0009 s6): chat (Streamlit with OIDC) and the rag-index one-shot. Build context: this directory.
# The application code (apps/chat, ai/) is shipped as ConfigMaps by scripts/k8s.py, so a code change needs `make up` and no rebuild.
FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76
COPY requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
WORKDIR /app
ENV PYTHONPATH=/app
RUN useradd --system --uid 10001 app
USER app
