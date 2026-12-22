# Superset with the drivers and OAuth library the base image lacks (ADR-0007 s5), hash-locked in requirements.txt.
# Build context: this directory.
FROM apache/superset:6.1.0@sha256:16b50bbef6648912a79e3293d418fefa743ce555d36c5af6b85d859119ed7f88

USER root
COPY requirements.txt /tmp/requirements.txt
RUN uv pip install --python /app/.venv/bin/python --no-cache --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
USER superset
COPY superset_config.py /app/pythonpath/superset_config.py
