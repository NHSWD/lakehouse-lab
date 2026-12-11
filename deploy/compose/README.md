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
  `make reset CONFIRM=yes` (also deletes `.env`). Needed after changing the catalog
  properties in `polaris/catalog-init.sh`, because an existing catalog keeps its properties.
- `make smoke-core` checks health, buckets, namespaces and a Trino `CREATE SCHEMA` / CTAS / `SELECT` / `DROP` through Polaris.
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
right env file and deletes `.env` only if that succeeded; then `make up` creates fresh secrets and volumes together.
`make env` never overwrites, so the mismatch only happens if `.env` is deleted by hand.
