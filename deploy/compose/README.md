# Compose: `core`, `etl` and `governance` profiles

Paths are relative to this directory: image contexts are in `../images/`, runtime configs in `../config/`.

Design: `docs/adr/0003-m1-slice-architecture.md` and `docs/adr/0005-m2-ingestion-architecture.md`; budgets: ADR-0002 and `deploy/budgets.toml`; host ports: `deploy/ports.toml`.
The tables show the default host ports; each is a `PORT_<NAME>` variable in `.env` (see the root README to change one).

| Service | Image (tag@digest, multi-arch index) | `mem_limit` | Host port (127.0.0.1) | Health check |
|---|---|---|---|---|
| seaweedfs (alias `seaweedfs-s3`) | chrislusf/seaweedfs 4.57 | 768 MiB | 9333, 9340 (volume), 8889 (filer), 8333 (S3) | S3 port answers + master status |
| postgres | postgres 17.12-alpine | 0.5 GiB | 5432 | `pg_isready` |
| polaris-bootstrap (one-shot) | apache/polaris-admin-tool 1.9.1 | 0.5 GiB (`-Xmx320m`) | none | exempt |
| polaris | apache/polaris 1.9.1 | 1 GiB (`-Xmx700m`) | 8181 API, 8182 management | `/q/health/ready` |
| polaris-catalog-init (one-shot) | curlimages/curl 8.18.0 | 64 MiB | none | exempt |
| trino | trinodb/trino 484 | 3.25 GiB (`-Xmx1700m`) | 8090 (HTTP), 8443 (HTTPS, self-signed) | `/v1/info` `starting:false` |

`core` total 6.06 GiB of 6.25.

### `etl` (`make compose-up PROFILES=etl`)
| Service | Image | `mem_limit` | Host port (127.0.0.1) | Health check |
|---|---|---|---|---|
| spark (Spark Connect, `local[*]`) | built from `../images/spark/` (Spark 4.1.4, Iceberg 1.12.0) | 3 GiB (driver 2g) | 4040 UI; Connect 15002 is internal only | Connect port + UI API |
| dagster-daemon (code server + daemon) | built from `../images/dagster/` | 1.5 GiB | none | gRPC health + daemon liveness |
| dagster-webserver | same image | 1 GiB | 3010 | `/server_info` |
| shop-api (mock REST source) | the dagster image (`python -m ingestion.shop_api`) | 128 MiB | none; `shop-api:8000` | `/health` |
| redpanda (Kafka broker) | redpandadata/redpanda v26.3.2 | 768 MiB (`--memory 512M`) | none; `redpanda:9092` | admin `/v1/status/ready` |
| jupyterlab | built from `../images/jupyter/` | 768 MiB | 8888 | authenticated `/api/status` |

`etl` total 7.12 GiB of 8; `core+etl` 12.69 GiB of 14.

Measured with `docker stats` after `sh scripts/smoke_etl.sh` (ADR-0002, M1 Max, 2026-12-14; peak is the cgroup `memory.peak`):

| Service | Used / limit | Peak |
|---|---|---|
| spark | 1194 / 3072 MiB | 1205 MiB |
| dagster-daemon | 281 / 1536 MiB | 514 MiB |
| dagster-webserver | 129 / 1024 MiB | |
| redpanda | 137 / 768 MiB | 163 MiB |
| jupyterlab (no notebook open) | 71 / 768 MiB | 180 MiB |
| shop-api | 13 / 128 MiB | 28 MiB |

`etl` used 1.8 GiB and `core` 1.55 GiB (Trino 1089, Polaris 320, SeaweedFS 147, Postgres 28 MiB).

## JupyterLab
Open `http://127.0.0.1:8888` and log in with `JUPYTER_TOKEN` from `.env`. `make compose-up` and `make env` add it to an older `.env`;
`make compose-down` needs it there too. Without the token every API request is refused. The notebook holds the pipeline principal and
the static S3 key (ADR-0005 s7). Files created in the container are **not kept** after `make compose-down`.

## Redpanda and the shop API
Both are reachable only on the Compose network and have no authentication. Redpanda is under the Redpanda Community License
(source-available); its metrics reporting to the vendor is off. Topics live on the `redpanda-data` volume, so `make compose-down` keeps
them and `make reset` drops them.

- Both images are built locally by `make compose-up` (the first build downloads a few hundred MB; later builds are cached). Base
  images are pinned by digest, JARs by SHA-256 and Python packages by hash. After editing `../images/dagster/requirements.in` run
  `uv pip compile deploy/images/dagster/requirements.in --python-version 3.12 --universal --generate-hashes -o deploy/images/dagster/requirements.txt`
  (the same with `../images/jupyter/` for the JupyterLab image).
- `sh scripts/smoke_etl.sh` (needs the stack up) checks health and both UIs, then writes a scratch Iceberg table through Spark Connect
  from a `landing` CSV, reads it with Trino and DuckDB (REST attach) and removes it. It also calls the shop API, does a
  Redpanda round trip on a scratch topic, checks that JupyterLab refuses requests without the token and runs its clients.
- The code location (`orchestration/`, with `ingestion/`, `../images/spark/` and `transform/`) is baked into the Dagster image, so its
  build context is the repo root, restricted by `../images/dagster/Dockerfile.dockerignore`; `make compose-up` rebuilds after a code change.
  Runs execute in the `dagster-daemon` container, one run at a time, all steps in one process (1.5 GiB limit; measured peak
  about 0.9 GiB at 1M orders).
- Clients in the code location read `SPARK_REMOTE` (`sc://spark:15002`), `TRINO_HOST` and `TRINO_PORT` from `.env`.
  An older `.env` must have these three added.
- Spark's configuration, including the pipeline credential and S3 key, is rendered at start into a tmpfs
  (`../config/spark/entrypoint.sh`). The Connect port and Dagster's gRPC port are unauthenticated and reachable only on the Compose
  network; the Dagster UI has no login and is bound to `127.0.0.1`.

## Use
- `make compose-up` generates `.env` (git-ignored, 0600, existing values never overwritten) from `.env.example` and `deploy/ports.toml`, runs the budget guard, then
  `docker compose up -d --wait --build`. `make compose-down` removes containers and keeps data volumes; to reset all data run
  `make reset CONFIRM=yes` (also deletes `.env`). Needed after changing the catalog
  properties in `../config/polaris/catalog-init.sh`, because an existing catalog keeps its properties.
- `sh scripts/smoke_core.sh` checks health, buckets, namespaces and a Trino `CREATE SCHEMA` / CTAS / `SELECT` / `DROP` through Polaris.
- A bare `docker compose` needs `COMPOSE_ENV_FILES=<repo>/.env` (the Makefile sets it in its recipes only).
- Secrets exist only in `.env` and reach containers through Compose variables. SeaweedFS renders its `s3.json` identities file
  from `S3_*` into a tmpfs at start. No Docker socket is mounted anywhere.
- Startup order: postgres, seaweedfs -> polaris-bootstrap -> polaris -> polaris-catalog-init (buckets `S3_BUCKET_LANDING` and
  `S3_BUCKET_WAREHOUSE`, catalog `POLARIS_CATALOG`, principal `POLARIS_PIPELINE_PRINCIPAL`, namespaces `bronze`/`silver`/`gold`; all idempotent) -> trino.
- Nothing hard-codes endpoints or the catalog name; they come from `.env` (defaults from `.env.example`): `S3_ENDPOINT`
  (`http://seaweedfs-s3:8333`), `S3_REGION` (`us-east-1`), `POLARIS_URL` (`http://polaris:8181`) and `POLARIS_CATALOG`
  (`lakehouse`, also Trino's catalog name), `S3_BUCKET_LANDING` (`landing`), `S3_BUCKET_WAREHOUSE` (`warehouse`),
  `POLARIS_PIPELINE_PRINCIPAL` (`pipeline`) and `POLARIS_REALM` (`POLARIS`). Namespaces `bronze`/`silver`/`gold` are fixed. Clients use path style and the static key; host runs set
  `S3_ENDPOINT=http://127.0.0.1:8333`. An older `.env` without the eight non-secret names must have them added.
  Curl's `--aws-sigv4` mis-signs keys containing a raw `=` (Hive `dt=...`): percent-encode it as `%3D` when testing by hand.

## Warning: do not regenerate `.env` over existing volumes
Postgres roles and the SeaweedFS identity are created from the `.env` values at first start; Polaris keeps its realm and
principals in Postgres. If `.env` is deleted and regenerated while the data volumes exist, the new secrets no longer match
and Postgres, Polaris and S3 access break. To start from scratch use `make reset CONFIRM=yes`: it runs `down -v` with the
right env file, deletes the minikube cluster, and deletes `.env` only if both succeeded; then `make compose-up` creates fresh secrets and volumes together.
`make env` never overwrites a value, so the mismatch only happens if `.env` is deleted by hand.

### `governance` (`make compose-up PROFILES=etl,governance`, ADR-0006)
`make compose-up` first starts `postgres` and runs `scripts/governance_db.sh`, which creates the `keycloak` and `openmetadata_db` databases
idempotently (the init script only runs on a fresh volume, so an existing stack needs no `make reset`).

| Service | Image (tag@digest, multi-arch) | `mem_limit` | Host port (127.0.0.1) | Health check |
|---|---|---|---|---|
| keycloak | quay.io/keycloak/keycloak 26.8.3 (`-Xmx640m`), realm from `../config/keycloak/realm.json` | 1 GiB | 8180 | bash `/dev/tcp` GET `:9000/health/ready` |
| oauth2-proxy-dagster / -jupyter | oauth2-proxy v7.15.6-alpine | 64 MiB each | 8150 / 8151 | `/ping` |
| opensearch | opensearch 3.4.0 (single node, security off) | 1.25 GiB | none | cluster health |
| openmetadata-migrate (one-shot) | openmetadata/server 2.1.1 | 1 GiB | none | exempt |
| openmetadata-server | openmetadata/server 2.1.1 (`-Xmx768m`) | 1.5 GiB | 8585 (admin 8586 internal) | admin `/healthcheck` |

`governance` total 5.0 GiB of 6 (audit-writer 128 MiB added by G3, measured 13 MiB; the ingestion one-shot runs at scale 0); `core+etl+governance` 16.69 GiB of 20.
Measured with `docker stats` after `sh scripts/smoke_governance.sh`: keycloak 564 MiB, opensearch 960 MiB, openmetadata-server 926 MiB, proxies 9 MiB each.

- **TLS for Trino:** `make env` creates a self-signed PEM (certificate and private key, mode 0644, demo only: do not reuse it elsewhere) in `../config/trino/tls/` (git-ignored; SAN `localhost`, `trino`, `127.0.0.1`) and Trino serves HTTPS on 8443
  next to the unchanged HTTP listener on 8090. Existing clients (dbt, Dagster, notebooks, smoke scripts) keep working; OAuth2, HTTPS-only and the
  service-account switch land together in G1/D11 (ADR-0006 s3).
- **Issuer:** `http://localhost:${PORT_KEYCLOAK}/realms/<realm>` for browsers and `iss`; containers use `http://keycloak:8080` for token and JWKS
  (oauth2-proxy runs without discovery). No `/etc/hosts` change was needed.
- **Secrets:** Keycloak DB/admin passwords, client secrets, cookie secrets and `TRINO_SHARED_SECRET` are generated into `.env` by `make env`
  (an existing `.env` gets the missing ones and missing non-secret defaults, never an overwrite).
- `sh scripts/smoke_governance.sh` checks all of the above (needs `etl` for the SSO proxy upstreams).

## Audit log (issue #149)
`audit-writer` (python:3.13-alpine pinned by digest, `governance/audit_writer.py` bind-mounted, 128 MiB, internal port 8700, health `/health`)
receives Trino's completed-query events (`../config/trino/http-event-listener.properties`, loaded in oauth2 mode only, bearer `AUDIT_INGEST_TOKEN`)
and polls the Keycloak login events (admin API, client `svc-audit-writer` with `view-events` and the `kc-admin-api` scope
Keycloak 26.8 requires). Both land in `<catalog>.audit.events` through Trino as `service-account-svc-audit-writer`, the only user
that may write the `audit` schema. Only `auditor` reads it; everyone else, the engineer included, is denied. Trino does not wait for the
writer: a stopped writer costs no query (the events of that window are lost, and the writer retries inserts while Trino is down).
Checks: `governance/check_audit.py` (run by `sh scripts/smoke_governance.sh`).

## Governance access (issues #146, #148)
With the `governance` profile `make compose-up` sets `TRINO_AUTH=oauth2`: Trino serves HTTPS only, every client logs in to
Keycloak with its own service account (`svc-dbt`, `svc-dagster`, `svc-e2e`, `svc-notebooks`, `svc-exporter`) and the rules in
`../config/trino/rules.json` (generated by `python3 -m governance.rules`) apply. Without it Trino stays open on plain HTTP as in
M2. **Open mode (`TRINO_AUTH=none`) is local-dev only**: `allow-all` trusts the `X-Trino-User` header, so it is safe only because
Trino's host ports bind to `127.0.0.1` (a unit test pins this in both modes). Compose has no default for `TRINO_AUTH` and
refuses to start without `none` or `oauth2` (`make compose-up` sets it; export it yourself for raw `docker compose` calls). `realm.json` is only imported into an empty Keycloak; to apply a changed file to a running stack use
`python3 -m governance.apply_realm`. Persona checks: `governance/check_personas.py` (run by `sh scripts/smoke_governance.sh`).

## `bi` and `obs` (ADR-0007, issue #179)
`make compose-up PROFILES=bi,obs` (core is implied; the full M4 set is `etl,governance,bi,obs`, 23 GiB of budget under the 24 GiB cap).
`make compose-up` creates the `superset` database and the `exporter` role in the core Postgres (`scripts/bi_obs_db.sh`, idempotent).
`sh scripts/smoke_bi.sh` and `sh scripts/smoke_obs.sh` check them. With `governance` in the profiles, users log in through Keycloak; the local
`admin` accounts are `SUPERSET_ADMIN_PASSWORD` and `GRAFANA_ADMIN_PASSWORD`.

Dashboards are code. Edits made in the UIs are lost (Superset) or refused (Grafana).

- Superset: `../config/superset/assets/` (an unpacked assets export: database `cube_sql`, datasets, charts, the `sales` and `funnel`
  dashboards), imported by `superset-init` through `../config/superset/import_assets.py`. The import overwrites by UUID. Queries run on
  the Cube SQL API as the logged-in persona, so Trino scopes the data. `auditor` gets no dashboard.
- Grafana: `../config/grafana/dashboards/*.json` (containers against the RAM budgets, query engines, pipeline health, storage and
  catalog). The budgets and service lists are written into `containers.json`; a unit test compares them with
  `deploy/budgets.toml` and the compose file.
- `dagster-exporter` (`orchestration/exporter.py`) serves Dagster runs and asset checks (every minute) and Iceberg
  freshness, snapshot and file counts (every 5 minutes, through Trino as `svc-exporter`). `lakehouse_exporter_up{source}` is 0
  when the source is down, and `sh scripts/smoke_obs.sh` fails if a source the started profiles provide stays 0 (`dagster` with `etl`,
  `trino` with `governance`) or cannot be read when it runs (it reads each one once more, on demand). `svc-exporter` is read-only and may only read the `$snapshots` and `$files` metadata tables
  (without the column bounds); it cannot list tables, so they are named in `exporter.TABLES`. On an existing stack run
  `make compose-up`, then `python3 -m governance.apply_realm` (new client) and restart Trino (new rules).
- Prometheus scrapes Trino over HTTPS as `svc-prom` (`../config/prometheus/trino.yml.tmpl`, added only when `governance` is selected)
  and keeps only the series the dashboard uses.
- OpenMetadata shows the Superset dashboards after `make metadata-ingest`; its `--verify` checks the lineage to gold.

| Service | Image | `mem_limit` | Host port (127.0.0.1) | Health check |
|---|---|---|---|---|
| cube | cubejs/cube v1.8.42 | 512 MiB | 8100 (REST); SQL API 15432 internal | `/readyz` |
| superset-init (one-shot) | built from `../images/superset/` (6.1.0 + psycopg2, trino, authlib) | 768 MiB | none | exempt |
| superset | same image | 1 GiB | 8088 | `/health` |
| prometheus | prom/prometheus v3.17.0 (2 days retention) | 512 MiB | 9090 | `/-/ready` |
| grafana | grafana/grafana 13.4.0 | 640 MiB | 3030 | `/api/health` |
| cadvisor | ghcr.io/google/cadvisor v0.61.1 | 128 MiB | none | `/healthz` |
| postgres-exporter | prometheuscommunity/postgres-exporter v0.21.1 | 64 MiB | none | `/metrics` |
| dagster-exporter | built from `../images/dagster-exporter/` (python 3.12 + prometheus_client, trino) | 128 MiB | none | `/metrics` |

`bi` limits sum to 2.3 GiB of 3, `obs` to 1.47 GiB of 1.5. cAdvisor is
privileged and mounts the Docker socket read-only, so it is effectively root on the VM: it publishes no port and nothing else
mounts the socket. The Cube models mount from `semantic/` (AI1). Measured after both smokes: cube 137, superset 200, grafana
352, prometheus 59, cadvisor 24, postgres-exporter 12 MiB. Working-set peaks with the D12 dashboards: grafana 495 of
640, cadvisor 37 of 128, dagster-exporter 28 MiB.
