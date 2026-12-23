# ADR-0014: Polaris vends the S3 credentials for tables

- Status: accepted
- Tag: **executive** (#360 option (b) chose vended credentials; #361 keeps "no static key reaches the warehouse bucket" and moves
  the streaming checkpoint)
- Date: 2026-12-23
- Deciders: executive, platform-engineer
- Inputs: `docs/research/0011-polaris-seaweedfs-vended-credentials.md` (desk research and cluster spike), ADR-0003
- Amends: ADR-0003 sections 3 and 4

## Context
ADR-0003 gave every client the one static SeaweedFS identity, which is admin on every bucket. A Polaris grant then limited what
the catalog showed, not the files a key holder could reach. The spike showed that Polaris 1.9.1 can vend SeaweedFS 4.57 STS
credentials for one table, that Trino, Spark and DuckDB can use them, and that access outside the table is refused.

## Decision

### 1. Tables: vended credentials
- The catalog drops `stsUnavailable` and sets `kmsUnavailable: true`. No `roleArn` and no SeaweedFS IAM configuration file.
  catalog-init writes these settings to a new and to an existing catalog.
- Every table client asks for delegation and holds no S3 key for tables: Trino
  (`iceberg.rest-catalog.vended-credentials-enabled=true`), Spark (`header.X-Iceberg-Access-Delegation=vended-credentials`) and
  DuckDB (its default mode, no S3 secret). dbt goes through Trino.
- A credential covers one table's location, read-only or read-write as the principal's grants say, for Polaris's default of
  1 hour.

### 2. Two static identities
| Identity | `.env` names | SeaweedFS rights | Held by |
|---|---|---|---|
| `polaris` | `S3_ADMIN_ACCESS_KEY`, `S3_ADMIN_SECRET_KEY` | admin | SeaweedFS, Polaris, catalog-init |
| `lab` | `S3_ACCESS_KEY`, `S3_SECRET_KEY` | read, write, list, tag on `landing` and `checkpoints` | Spark, Dagster daemon, host tools |

Trino and JupyterLab hold neither. `make up` adds the admin pair to an existing `.env`, and the existing `S3_*` pair loses its
admin rights.

### 3. Access that is not through a table
- **Landing bucket** (generator, dlt, Spark's bronze load, the manifests): the `lab` key.
- **Streaming checkpoint**: Spark writes it through Hadoop S3A, which vending does not cover. It moves from
  `warehouse/_checkpoints/` to the new bucket `checkpoints` (`S3_BUCKET_CHECKPOINTS`), with the `lab` key.
- **Table maintenance** lists orphan files through the table's own `FileIO` (`prefix_listing => true`), so it needs no key.

## Consequences
- **A CTAS in Trino or Spark that runs longer than the credential lifetime fails**: the client refreshes through the table's
  endpoint, which answers 404 for a table that is not committed yet. This includes a dbt table model. Inserts into an existing
  table refresh and succeed. `STORAGE_CREDENTIAL_DURATION_SECONDS` raises the lifetime if a run ever gets near it.
- An existing stack starts the clickstream stream with an empty checkpoint: it reads the retained topic again and bronze gets
  duplicates, which silver removes. `make reset CONFIRM=yes` avoids them. The old `_checkpoints/` files stay unused.
- Masks and row filters still exist only in Trino. The holder of the `pipeline` principal (JupyterLab included) can get
  credentials for every table.
- A SeaweedFS session of an admin is limited only by the session policy Polaris sends, so the core smoke test checks the
  refusals on every run.
- Host tools cannot use vended credentials: the endpoint Polaris returns is the in-cluster name.

## Alternatives considered
- **A static identity per client limited by bucket**: one warehouse bucket holds every table, so it cannot separate tables.
- **The checkpoint stays in the warehouse bucket with a key limited to its prefix**: keeps a static key that reaches the
  warehouse, against the acceptance criterion; the executive chose to move it.
