# Plan: AI agent engineering team + local data lakehouse

## Context
We start from nothing. The goal is a **learning/portfolio-grade local data lakehouse** built by a **team of Claude Code agents**. You are the executive: you talk only to a **Staff Engineer/Architect** agent. It turns your input into plans, ADRs and tasks, hands them to specialist sub-agents, and escalates only what needs your decision. It runs on your **MacBook Pro M1 Max, 32 GB** (ARM64, Docker + minikube), using the Claude Code CLI locally. Work lives in a **new public GitHub repo** (placeholder name, `lakehouse-lab`).

Milestone 0 is **agent-team bootstrap only**, proven on a tiny task, before any lakehouse work starts.

## Decisions captured from the interview
| Area | Decision |
|---|---|
| Agent framework | Claude Code native: CLAUDE.md + `.claude/agents/*.md` subagents, repo files as shared state |
| Runtime | Your local Mac (Claude Code CLI, Docker, minikube) |
| Object storage | SeaweedFS (S3 gateway) |
| Table format / catalog | Apache Iceberg + Apache Polaris (REST, RBAC) |
| Engines | Spark (ETL, Iceberg maintenance, streaming), Trino (interactive/BI/semantic), DuckDB (dev/tests/notebooks) |
| Orchestration / transform | Dagster + dbt (dbt-spark for heavy work, dbt-trino where it fits; ADR) |
| Data domain | Synthetic e-commerce: orders, customers, products, clickstream, with generated PII |
| Ingestion | Batch files to a landing bucket; REST APIs (dlt); streaming clickstream (broker + sink: **architect decides**, Redpanda likely) |
| Governance | Catalog + lineage, RBAC/row filters/column masks, DQ + data contracts, PII classification + masking + audit |
| Metadata platform | **Architect decides** (OpenMetadata vs DataHub, judged by RAM budget) |
| Semantic layer | **Architect decides** (Cube vs MetricFlow) |
| AI | Text-to-SQL agent over the semantic layer, RAG over metadata/docs; Claude API, with Ollama as local fallback and for embeddings; pgvector |
| Identity | Keycloak SSO (OIDC) with demo personas mapped to Polaris, Trino, the semantic layer and the catalog |
| Front-ends | Superset, a chat UI (Streamlit/Chainlit), JupyterLab, Prometheus + Grafana |
| Deploy model | Helm on minikube, with Kustomize overlays where an upstream chart needs patching. Docker Compose was used up to M6 and is removed in M7 (ADR-0011) |
| Tooling | **Architect decides** in ADR-0001 (expected: Python 3.12 + uv + ruff + pytest, Makefile/Taskfile, pinned multi-arch images) |
| Quality bar | Strong: lint, unit tests, chart checks and nightly minikube demos in CI, QA review, docs/runbook updates on every PR; a scripted e2e demo for each milestone |
| Tracking | GitHub Issues + Project board, branch per task, PRs, GitHub Actions; ADRs/specs as markdown |
| Communication | Chat with the Staff Engineer, which keeps the pinned `status` issue and the `decision` issues up to date |
| Autonomy | Milestone gates: you approve each milestone plan, ADRs marked *executive*, and the end-of-milestone demo. **You merge every PR**, based on the Staff Engineer's merge recommendation and management summary |
| Escalate always | Scope changes; security/secrets/cost (paid APIs, Claude API spend over budget, public exposure); repeated failure (3 attempts, or an unresolved dev–QA dispute) |
| Not escalated | Tool/stack swaps: the architect may swap after an ADR and must flag it in the next brief |
| Parallelism | Parallel sub-agents in git worktrees; one "stack owner" lock for the running Docker stack and ports |
| Models | Tiered: Staff Engineer on Opus; QA/Reviewer, Platform, Data, Governance, AI and Researcher on Sonnet; escalate to Opus when stuck |
| Pace | No deadline |

## Agent team design
Agent definitions live in `.claude/agents/`. Each file has frontmatter (name, description, tools, model) and a system prompt covering role, owned paths, definition of done, and when to consult the architect.

| Agent | Model | Owns | Key responsibilities |
|---|---|---|---|
| **staff-engineer** (main session via `CLAUDE.md`) | Opus | `docs/adr`, `docs/milestones`, the GitHub board (pinned `status` issue, `decision` issues) | Turns your intent into milestone plans and issues; writes ADRs; hands out tasks; integrates work; holds the escalation gate; reports to you |
| **researcher** | Sonnet | `docs/research/` | Reads external docs (versions, ARM64 images, config, compatibility matrices); writes short research notes with sources; runs spikes on request. Read-mostly |
| **platform-engineer** | Sonnet | `deploy/`, `Makefile`, `.github/workflows` | Profiles, networking, secrets via `.env`, health checks, RAM budget, Keycloak, observability, Helm/minikube |
| **data-engineer** | Sonnet | `ingestion/`, `transform/` (dbt), `orchestration/` (Dagster), `spark/` | Data generator, bronze/silver/gold, Iceberg maintenance, streaming, Dagster assets |
| **governance-engineer** | Sonnet | `governance/` | Polaris/Trino RBAC, masks and row filters, metadata platform, lineage, DQ and contracts, PII tagging, audit |
| **ai-engineer** | Sonnet | `semantic/`, `ai/`, `apps/chat` | Semantic layer, text-to-SQL agent, RAG + pgvector, LLM provider abstraction, evals |
| **qa-reviewer** | Sonnet | `tests/e2e`, review checklists, milestone demo scripts | Writes and runs e2e tests on its own; reviews every PR against the definition of done; can block merges; owns the milestone demo scripts |

### Workflow (written into CLAUDE.md and `docs/process/`)
1. **Intake**: you state a goal. The Staff Engineer clarifies it, then drafts `docs/milestones/Mx.md` (scope, acceptance criteria, demo script, task breakdown, parallelism map, risks). It is opened as a `decision` issue for your approval.
2. **Planning**: once you approve, the Staff Engineer creates GitHub Issues (labels: `agent:<role>`, `milestone:Mx`, `type:*`) and asks the researcher for any open unknowns first.
3. **Execution**: the Staff Engineer launches sub-agents (in parallel where independent), each in its own git worktree and Conventional Branch (see below). Agents consult the architect by returning a structured "question/blocker" result rather than guessing on cross-cutting matters.
   Commits follow Conventional Commits 1.0.0 and branches follow Conventional Branch (`feature/make-doctor`); the role is carried by the `agent:<role>` label and an `Agent: <role>` commit trailer. Recorded in ADR-0001, enforced in CI and `make pr-ready`.
4. **Self-verification**: a dev agent must run lint, unit tests and the relevant smoke test before opening a PR, and fill in the PR template (what changed, how it was tested, docs touched, RAM impact).
5. **Review**: qa-reviewer reviews and runs integration tests. If the stack is needed, it takes the stack lock (`make stack-lock`). Up to 3 fix loops, then it escalates.
6. **Ready-for-merge gate**: the Staff Engineer runs `make pr-ready PR=<n>`, a script over `gh`. A PR counts as ready only if **every** check passes:
   - all required CI checks are green on the latest commit, and the branch is up to date with `main`;
   - the QA verdict is `APPROVED` on the **latest commit SHA**, recorded as a structured QA comment plus the `qa:approved` label (an authored push invalidates the verdict; merges of `main` into the PR do not when the changed-file fingerprint `QA-Diff` is unchanged and CI is green on the new head, ADR-0004);
   - no unresolved review threads, and no open `blocker` issues linked to the PR;
   - the PR template is complete, with every acceptance criterion from the linked issue ticked and backed by evidence (test name, command output or screenshot);
   - docs/runbook were updated, or "N/A" is justified.

   This stays push-based: the QA sub-agent's final result goes straight back to the Staff Engineer, which then runs the gate script. Nothing polls.
7. **Merge recommendation**: when the gate passes, the Staff Engineer labels the PR `ready-for-merge`, posts a **management summary** comment (the queue is `gh pr list --label ready-for-merge`; nothing authored is pushed to the PR after QA approval). The summary covers what changed and why, the milestone impact, test evidence, risks, RAM/cost impact and how to roll back. **You do the merging. Agents never merge.**
   - Enforcement: agents push through a separate GitHub **bot account** using a **classic PAT with `repo` + `workflow` scopes** (a fine-grained PAT can't be scoped to a repo the bot doesn't own; `workflow` is needed to push `.github/workflows/*`). A classic PAT can't withhold merge rights, so the bot is only a Write collaborator on this one repo and the no-merge guarantee comes from branch protection plus the settings deny below. Branch protection on `main` requires checks plus one approving review from you. The bot account is needed because GitHub doesn't let you approve PRs opened under your own account. On top of that, `.claude/settings.json` denies `gh pr merge`.
   - Your feedback loop: you either approve and merge, or request changes on GitHub. The Staff Engineer reads your review, removes `ready-for-merge`, opens follow-up tasks and sends the PR back through steps 3–6.
8. **Milestone close**: the QA-owned `make demo-mx` passes from a clean state. The Staff Engineer writes the milestone report and you review the demo.

### Shared state (files, issues and labels)
- `CLAUDE.md`: Staff Engineer persona, operating rules, escalation rules, repo map, commands.
- Pinned GitHub issue labelled `status`: current milestone, progress, risks, next steps (edited in place each session; no PR).
- GitHub issues labelled `decision`: an executive queue (each gives the context, options, and the architect's recommendation; closing the issue with a comment records your answer).
- Merge queue: PRs labelled `ready-for-merge` (`gh pr list --label ready-for-merge`), each with its management summary comment.
- `docs/adr/NNNN-*.md`: MADR format, each tagged `executive` or `team`.
- `docs/process/definition-of-done.md`, `docs/process/agent-protocol.md` (handoff and result format, stack lock, worktree rules), `docs/process/qa-and-gate.md` (verdicts, gate, branch updates).
- `.github/ISSUE_TEMPLATE/task.md`, `.github/pull_request_template.md`.
- `.claude/settings.json`: permission allowlist (make, docker, uv, git, gh; from M6, `make k8s-*` targets only, which pin `--context minikube`, with no raw kubectl or helm rules) and hooks such as running format and lint after edits.

## Milestone roadmap (each one ends with a demo you review)
- **M0: Team bootstrap**: the repo, CLAUDE.md, the 7 agent definitions, process docs, issue/PR templates, CI skeleton (lint + tests), ADR-0001 (tooling conventions), ADR-0002 (RAM budget and Compose profile strategy). *Proof task*: a tiny feature (for example `make doctor`, which checks Docker, RAM, arch and ports). It goes through research → issue → dev → QA review → merge with no help from you.
- **M1: Thin vertical slice**: SeaweedFS + Polaris + Spark + Trino + Dagster + dbt. Synthetic `orders`: landing → bronze → silver → gold Iceberg tables, queried in Trino and DuckDB. Compose profiles `core` + `etl` (see ADR-0002).
- **M2: Full medallion + ingestion**: the full e-commerce model (star schema), REST ingestion via dlt, streaming clickstream (spike + ADR first), Iceberg maintenance jobs, JupyterLab.
- **M3: Governance**: Keycloak personas, Polaris/Trino RBAC, PII masks and row filters, metadata platform (ADR), lineage from dbt, Dagster and Trino, DQ gates and contracts, audit log.
- **M4: Semantic layer + BI**: semantic-layer ADR and implementation, governed metrics, Superset dashboards, Prometheus + Grafana.
- **M5: AI layer**: an LLM provider abstraction (Ollama by default; the Claude adapter is built but off, per M5 decision 2), a text-to-SQL agent through the semantic layer that respects personas, RAG over metadata/docs in pgvector, the chat UI, and an eval suite for SQL accuracy.
- **M6: Kubernetes**: Helm/Kustomize to minikube (upstream charts first, Kustomize overlays for patches, one umbrella chart and one namespace per profile, all six profiles together), parity tests against Compose, and a K8s runbook. Plan: `docs/milestones/M6.md`.
- **M7: Kubernetes only**: Docker Compose is removed; minikube is the one deployment path. Plan: `docs/milestones/M7.md`.
- **M8: Portfolio polish**: architecture diagrams, README, a recorded demo walkthrough, a hardening pass.

RAM guard-rail (ADR-0002, ADR-0011): the Docker Desktop VM is 22 GiB. Pod requests plus the control plane stay within the VM's memory minus a 2 GiB margin, and each profile's namespace quota caps its limits. Profiles are `core`, `etl`, `governance`, `bi`, `ai`, `obs`; each milestone demo states which it uses.

## Immediate next step after approval (M0 only)
1. Create the public GitHub repo. You run `gh repo create` on your Mac, or authorize access from this session. Also create the bot GitHub account, add it as a Write collaborator on this repo only and give it a classic PAT (`repo` + `workflow` scopes; never reuse it elsewhere). Then set up branch protection on `main`.
2. Write the M0 files listed above. This can be done in this cloud session and pushed, or in your local Claude Code session.
3. On your Mac: clone, run `claude` in the repo root. The main session loads CLAUDE.md and becomes the Staff Engineer.
4. The Staff Engineer runs the M0 proof task end to end and reports via the pinned `status` issue.

## Verification (M0 acceptance)
- `claude` in the repo shows the 7 agents (`/agents`). The Staff Engineer answers "what's the status?" from the pinned `status` issue.
- The proof task shows a full trail: a research note, a GitHub issue, an agent branch made in a worktree, a PR with a filled template, a QA review comment, green CI, and a Staff Engineer merge recommendation with a management summary. All of that happens without your intervention, and then you merge. A test confirms that an agent's attempt to merge is refused. A second test pushes a commit after QA approval and confirms that `make pr-ready` then fails until QA re-reviews.
- An escalation drill: give a fake scope-change request and check that it lands in a `decision` issue instead of being acted on.
- `make doctor` passes on your M1 Max.