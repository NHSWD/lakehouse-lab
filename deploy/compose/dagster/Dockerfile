# Dagster code-location image: webserver, daemon and code server, plus dbt, the Spark Connect client and DuckDB
# (ADR-0003 s2, s6, s7). Python packages are hash-locked in requirements.txt. Build context: the repo root
# (Dockerfile.dockerignore lists what may enter it).
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    DAGSTER_HOME=/opt/dagster/home \
    PYTHONPATH=/opt/dagster/code \
    DBT_SEND_ANONYMOUS_USAGE_STATS=false

RUN useradd --create-home --uid 1000 dagster
COPY deploy/compose/dagster/requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
# the storage directory is a named volume shared by both services; it takes this ownership on first use
RUN mkdir -p /opt/dagster/home/storage /opt/dagster/code && chown -R dagster:dagster /opt/dagster
COPY --chmod=0755 deploy/compose/dagster/entrypoint-code.sh /opt/dagster/entrypoint-code.sh

USER dagster
WORKDIR /opt/dagster/home
# DuckDB extensions are installed at build time (ADR-0003 s7), so nothing is downloaded at run time
RUN python -c "import duckdb; c = duckdb.connect(); c.execute('INSTALL httpfs'); c.execute('INSTALL iceberg'); c.execute('INSTALL avro')"
# the code location, last so a code change rebuilds only these layers; dbt writes target/ and logs/ into transform/
COPY --chown=dagster:dagster ingestion /opt/dagster/code/ingestion
COPY --chown=dagster:dagster orchestration /opt/dagster/code/orchestration
COPY --chown=dagster:dagster spark /opt/dagster/code/spark
COPY --chown=dagster:dagster transform /opt/dagster/code/transform
