# OpenMetadata ingestion CLI (Trino, dbt and Dagster connectors), ADR-0006 s4. Packages are hash-locked in requirements.txt.
# Build context: this directory. The code that drives it (governance/ingest.py) is mounted, not copied.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

COPY requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
RUN useradd --create-home --uid 1000 ingest
USER ingest
WORKDIR /app
