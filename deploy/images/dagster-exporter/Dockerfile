# Pipeline exporter (ADR-0007 s6): prometheus_client and the Trino client, hash-locked in requirements.txt. The code is
# shipped as a ConfigMap from orchestration/. Build context: this directory.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt

USER nobody
