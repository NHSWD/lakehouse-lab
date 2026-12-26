# JupyterLab with the DuckDB, Trino and Spark Connect clients (ADR-0005 s7). Python packages are hash-locked in
# requirements.txt. Build context: this directory.
FROM python:3.14-slim@sha256:f184ac0582d6fbb935f7398493e0e2dc0a378afb0ee0ce9fe9cf42529e419f76

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN useradd --create-home --uid 1000 jupyter
COPY requirements.txt /tmp/requirements.txt
RUN pip install --require-hashes -r /tmp/requirements.txt && rm /tmp/requirements.txt
# no news fetched from the internet
RUN jupyter labextension disable "@jupyterlab/apputils-extension:announcements"
# logout goes to "sign out everywhere"
COPY jupyter_server_config.py /etc/jupyter/jupyter_server_config.py

USER jupyter
RUN mkdir /home/jupyter/work
WORKDIR /home/jupyter/work
# sample notebooks (ADR-0005 s7): copies, so edits stay in the container and the repo is untouched
COPY --chown=jupyter:jupyter notebooks/ /home/jupyter/work/
# installed as the runtime user, else DuckDB does not find them; nothing is downloaded at run time
RUN python -c "import duckdb; c = duckdb.connect(); c.execute('INSTALL httpfs'); c.execute('INSTALL iceberg'); c.execute('INSTALL avro')"

# login is by JUPYTER_TOKEN from the environment; the pod does not start without it
CMD ["jupyter", "lab", "--ip=0.0.0.0", "--no-browser"]
