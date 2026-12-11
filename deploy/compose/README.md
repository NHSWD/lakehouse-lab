# Compose: `core` profile

Design: `docs/adr/0003-m1-slice-architecture.md`; budgets: ADR-0002 and `deploy/budgets.toml`; host ports: `deploy/ports.toml`.

| Service | Image (tag@digest, multi-arch index) | `mem_limit` | Host port (127.0.0.1) | Health check |
|---|---|---|---|---|
| seaweedfs (alias `seaweedfs-s3`) | chrislusf/seaweedfs 4.57 | 1 GiB | 9333, 9340 (volume), 8889 (filer), 8333 (S3) | S3 port answers + master status |
| postgres | postgres 17.12-alpine | 0.5 GiB | 5432 | `pg_isready` |
| polaris-bootstrap (one-shot) | apache/polaris-admin-tool 1.9.1 | 0.5 GiB (`-Xmx320m`) | none | exempt |
| polaris | apache/polaris 1.9.1 | 1 GiB (`-Xmx700m`) | 8181 API, 8182 management | `/q/health/ready` |
| polaris-catalog-init (one-shot) | curlimages/curl 8.18.0 | 64 MiB | none | exempt |
| trino | trinodb/trino 484 | 2.5 GiB (`-Xmx1700m`) | 8090 | `/v1/info` `starting:false` |

`core` total 5.56 GiB of 6.

## Use
- `make up` generates `.env` (git-ignored, 0600, never overwritten) from `.env.example`, runs the budget guard, then
  `docker compose up -d --wait`. `make down` removes containers and keeps data volumes; to reset all data run
  `docker compose -f deploy/compose/docker-compose.yml --profile '*' down -v`. Needed after changing the catalog
  properties in `polaris/catalog-init.sh`, because an existing catalog keeps its properties.
- `make smoke-core` checks health, buckets, namespaces and a Trino `CREATE SCHEMA` / CTAS / `SELECT` / `DROP` through Polaris.
- A bare `docker compose` needs `COMPOSE_ENV_FILES=<repo>/.env` (the Makefile exports it).
- Secrets exist only in `.env` and reach containers through Compose variables. SeaweedFS renders its `s3.json` identities file
  from `S3_*` into a tmpfs at start. No Docker socket is mounted anywhere.
- Startup order: postgres, seaweedfs -> polaris-bootstrap -> polaris -> polaris-catalog-init (buckets `landing` and
  `warehouse`, catalog `lakehouse`, principal `pipeline`, namespaces `bronze`/`silver`/`gold`; all idempotent) -> trino.
- Clients inside Compose use `http://seaweedfs-s3:8333` (path style, static key); on the host `http://127.0.0.1:8333`.
  Curl's `--aws-sigv4` mis-signs keys containing a raw `=` (Hive `dt=...`): percent-encode it as `%3D` when testing by hand.

## Warning: do not regenerate `.env` over existing volumes
Postgres roles and the SeaweedFS identity are created from the `.env` values at first start; Polaris keeps its realm and
principals in Postgres. If you delete `.env` and regenerate it while the data volumes exist, the new secrets no longer match
and Postgres, Polaris and S3 access break. Reset together: `docker compose -f deploy/compose/docker-compose.yml --profile '*' down -v`,
then `rm .env`, then `make up`. `make env` never overwrites, so this only happens if you delete `.env` yourself.
