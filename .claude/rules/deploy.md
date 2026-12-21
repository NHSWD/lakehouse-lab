---
paths:
  - "deploy/**"
---

Follow the Kubernetes amendment in ADR-0002 and ADR-0010/0011; verify with `make up` and `make smoke`.

- Every workload belongs to a profile (one namespace per profile) and has a memory request and limit. `core` is always selected.
- Profile budgets live in `deploy/budgets.toml` and host ports in `deploy/ports.toml`. Change them only through an ADR
  (ADR-0002). `make up` refuses a profile set whose requests exceed the node's memory (`scripts/k8s.py budget` checks it in CI).
- Avoid host ports 5000, 7000, 80 and 443. Keep ports unique across profiles (a unit test checks this).
- Verify a change with `make doctor`, then `make up` and `make smoke`. Take `make stack-lock` first.
- Container-side ports live in `[container]` in `deploy/ports.toml` and reach the charts as `CPORT_<NAME>` via `make env`; never hard-code a port in a chart.
