# lakehouse-lab

A data lakehouse with governance, BI and a chat assistant, running on one Mac. It is a learning and portfolio project, built by a
team of [Claude Code](https://claude.com/claude-code) agents under [a written plan](docs/MASTER_PLAN.md), with every pull request
merged by a person.

- **Data:** files, a REST API and a clickstream land in Apache Iceberg tables (Apache Polaris catalog, SeaweedFS storage).
  Spark loads them, dbt models them on Trino, and Dagster orchestrates.
- **Governance:** Keycloak sign-in, column masks and row filters in Trino, PII classification and lineage in OpenMetadata, data
  contracts and an audit log.
- **Use:** Cube semantic layer, Superset dashboards, a chat that answers questions from the governed metrics, JupyterLab, and
  Prometheus with Grafana.

All data is synthetic, including the personal data. It runs on minikube and is not built for production.

```mermaid
flowchart LR
    engineer([Data engineer])
    analysts([Analysts, data scientist, business user])
    auditor([Auditor])

    subgraph mac[One Mac]
        lake[lakehouse-lab on minikube]
        ollama[Ollama, local models]
    end

    claude[Claude API, off by default]
    langsmith[LangSmith tracing, opt-in]

    engineer -->|runs pipelines, notebooks, SQL| lake
    analysts -->|dashboards, chat, SQL| lake
    auditor -->|reads the audit log| lake
    lake -->|model and embedding calls| ollama
    lake -.->|only with an API key| claude
    lake -.->|chat and eval traces| langsmith
```

More diagrams are in [the architecture overview](docs/architecture.md).

## What each milestone shows

| Milestone | Shows | Run | Runbook |
|---|---|---|---|
| [M1](docs/milestones/M1.md) | One path from order files to gold tables, read by Trino and DuckDB | `make demo-m1` (runs M2) | [M1](docs/runbooks/m1-slice.md) |
| [M2](docs/milestones/M2.md) | Batch, REST and streaming ingestion, a star schema and table maintenance | `make demo-m2` | [M2](docs/runbooks/m2.md) |
| [M3](docs/milestones/M3.md) | The same query giving each persona different data, lineage and audit | `make demo-m3` | [M3](docs/runbooks/m3.md) |
| [M4](docs/milestones/M4.md) | Governed metrics in Superset, and the stack in Grafana | `make demo-m4` | [M4](docs/runbooks/m4.md) |
| [M5](docs/milestones/M5.md) | Plain-language questions answered within the asker's permissions | `make demo-m5` | [M5](docs/runbooks/m5.md) |
| [M6](docs/milestones/M6.md) | The whole lakehouse on Kubernetes, installed with Helm | `make up` | [Kubernetes](docs/runbooks/k8s.md) |
| [M7](docs/milestones/M7.md) | Kubernetes as the only way to deploy, with all profiles together | `make demo-m7` | [Kubernetes](docs/runbooks/k8s.md) |

[M8](docs/milestones/M8.md), portfolio polish and security hardening, is in progress.

## Quick start

You need an Apple Silicon Mac with a 22 GiB Docker Desktop VM, 20 GB free on its disk, `minikube`, `kubectl`, `helm`,
`kustomize`, `uv` and Python 3.12 or newer as `python3` (the one that ships with macOS is too old).

```sh
make doctor                  # check the machine
make deps                    # once: fetch the pinned upstream charts
make up PROFILES=etl,bi      # install on minikube; writes .env with generated passwords
make smoke PROFILES=etl,bi   # check that it works
make forward PROFILES=etl,bi # open the ports; runs until Ctrl-C
```

Superset is then on port 8088 and Dagster, behind its sign-in, on 8150. The persona passwords are in `.env`. The `ai` profile
also needs [Ollama](https://ollama.com) running on the Mac.

Every port is in [`deploy/ports.toml`](deploy/ports.toml). Preflight results, stopping, resetting and the demos are covered in
[the operations runbook](docs/runbooks/operations.md).

## License

[Apache 2.0](LICENSE)
