# Superset with the drivers and OAuth library the base image lacks (ADR-0007 s5), hash-locked in requirements.txt.
# Build context: this directory.
FROM apache/superset:6.1.0-py312@sha256:477b16cf3c28bf573e6686605564bf1c680b5febac50c036d49566f5e59c4ca9

USER root
COPY requirements.txt /tmp/requirements.txt
RUN uv pip install --python /app/.venv/bin/python --no-cache --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
USER superset
COPY superset_config.py /app/pythonpath/superset_config.py
