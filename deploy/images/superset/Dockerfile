# Superset with the drivers and OAuth library the base image lacks (ADR-0007 s5). Build context: this directory.
FROM apache/superset:6.1.0@sha256:16b50bbef6648912a79e3293d418fefa743ce555d36c5af6b85d859119ed7f88

USER root
RUN uv pip install --python /app/.venv/bin/python --no-cache psycopg2-binary==2.9.10 trino==0.340.0 authlib==1.6.5
USER superset
COPY superset_config.py /app/pythonpath/superset_config.py
