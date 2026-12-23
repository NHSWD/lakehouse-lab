---
name: live-verify
description: Verify a change on the minikube cluster and record the evidence. Use when a PR changes charts, images, deployed config, cluster scripts, smoke or demo steps.
---

# Live verification

1. `make stack-lock`. The lock lives in the git common dir, so every worktree shares it.
2. `make up PROFILES=<touched profiles>`, then `make smoke PROFILES=<touched profiles>`. From a worktree against an already installed cluster, pass `LAKEHOUSE_ENV_FILE=<installing checkout>/.env` to both. Also copy `ca.pem` and `trino.pem` from the installing checkout's `deploy/config/trino/tls/` (git-ignored) to the same path; `make up` refuses without them. Never run `make env` in a worktree: it creates new random Secrets and gets past the guard in `make up`.
3. Record the command, head SHA and result in the PR.
4. `make stack-unlock`, even on failure.

## Rules
- Never run `make reset` or `minikube delete` on the `minikube` profile unless the executive approved it for this task. If a check needs fresh volumes (some demo steps do), return `BLOCKED` and ask.
- Run live only when the PR changes what happens in the cluster (charts, images, deployed config, cluster scripts, smoke or demo steps). Otherwise unit and render tests are the evidence.
- One live run per PR, on only the profiles it touches (`PROFILES=...`). The author runs it and records the command, head SHA and result in the PR. A later commit that changes cluster behaviour makes the record stale: run again.
- To pause between sessions use `minikube stop` / `minikube start`, which keep the releases; `make down` uninstalls them.
