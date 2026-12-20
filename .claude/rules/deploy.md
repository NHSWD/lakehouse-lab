---
paths:
  - "deploy/**"
---

These bullets cover Compose. For `deploy/k8s`, follow the Kubernetes amendment in ADR-0002 and verify with `make k8s-up` and
`make k8s-smoke`.

- Every service has a profile and a `mem_limit`. There are no profile-less services. `core` is always selected.
- Profile budgets live in `deploy/budgets.toml` and host ports in `deploy/ports.toml`. Change them only through an ADR
  (ADR-0002). The sum of `mem_limit` over running services must be <= 24 GiB.
- Avoid host ports 5000, 7000, 80 and 443. Keep ports unique across profiles (a unit test checks this).
- Verify a change with `make doctor`, then `make up` and `make smoke-core`. Take `make stack-lock` first.
- Container-side ports live in `[container]` in `deploy/ports.toml` and reach compose as `CPORT_<NAME>` via `make env`; never hard-code a port in compose.
