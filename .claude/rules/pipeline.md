---
paths:
  - "ingestion/**"
  - "transform/**"
  - "orchestration/**"
  - "spark/**"
---

- Landing is append-only: changing seed, orders, start date or days on a loaded stack needs a reset (ask first).
- Never name a column `_partition` (Iceberg metadata column).
- SCD2 needs one `dbt build` per simulated day, or intermediate customer versions are lost.
