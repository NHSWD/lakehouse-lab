# Pipeline exporter (ADR-0007 s6): prometheus_client and the Trino client, hash-locked in requirements.txt. The code is
# shipped as a ConfigMap from orchestration/. Build context: this directory.
FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt

USER nobody
