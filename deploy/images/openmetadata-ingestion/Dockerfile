# OpenMetadata ingestion CLI (Trino, dbt and Dagster connectors), ADR-0006 s4. Packages are hash-locked in requirements.txt.
# Build context: this directory. The code that drives it (governance/ingest.py) is mounted, not copied.
FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app

COPY requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
RUN useradd --create-home --uid 1000 ingest
USER ingest
WORKDIR /app
