# lakehouse-lab

A data lakehouse with governance, BI and a chat assistant, running on one machine. It is a learning and portfolio project, built by a
team of [Claude Code](https://claude.com/claude-code) agents under [a written plan](docs/MASTER_PLAN.md), with every pull request
merged by a person.

- **Data:** files, a REST API and a clickstream land in Apache Iceberg tables (Apache Polaris catalog, SeaweedFS storage).
  Spark loads them, dbt models them on Trino, and Dagster orchestrates.
- **Governance:** Keycloak sign-in, column masks and row filters in Trino, PII classification and lineage in OpenMetadata, data
  contracts and an audit log.
- **Use:** Cube semantic layer, Superset dashboards, a chat that answers questions from the governed metrics, JupyterLab, and
  Prometheus with Grafana.

All data is synthetic, including the personal data. The lab is built with production in mind: single sign-on, TLS to Trino,
secrets scoped per workload, network policies and a memory budget. It runs on a single-node minikube and is not
production-ready; some security hardening is still open.

```mermaid
flowchart LR
    engineer([Data engineer])
    analysts([Analysts, data scientist, business user])
    auditor([Auditor])

    subgraph machine[One machine]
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

More diagrams are in [the architecture overview](docs/architecture.md). A terminal recording and screenshots are in
[the walkthrough](docs/walkthrough.md).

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

You need a machine that can run Docker with 22 GiB of memory and 20 GB of free disk for it, plus `minikube`, `kubectl`,
`helm`, `kustomize`, `uv` and Python 3.14 or newer as `python3` (the one that ships with macOS is too old). It is developed on
Apple Silicon. Other platforms are untested, and `make doctor` warns on anything that is not arm64.

```sh
make doctor                  # check the machine
make deps                    # once, and after a pinned chart version changes: fetch the upstream charts
make up PROFILES=etl,bi      # install on minikube; writes .env with generated passwords
make smoke PROFILES=etl,bi   # check that it works
make forward PROFILES=etl,bi # open the ports; runs until Ctrl-C
```

Then open **http://localhost:8070** and sign in as any persona. The overview page lists the UIs that persona can use
(all the parts of the platform for `data_engineer`), each with its link,
whether it is reachable, its sign-in hint and deep links. Press `/` to search the UIs, endpoints, documents and demo commands.

Superset is then on port 8088 and Dagster, behind its sign-in, on 8150. The persona passwords are in `.env`.

Ports are declared in [`deploy/ports.toml`](deploy/ports.toml) and held in Flipt. To move one on an installed lab, run
`make config` and use the local page it prints
([Configuration](docs/runbooks/k8s.md#configuration)). Preflight results, stopping, resetting and the demos are covered in
[the operations runbook](docs/runbooks/operations.md).

## The chat assistant (`ai` profile)

The chat answers plain-language questions about the data. It queries Cube as the signed-in persona, so that persona's scope and
masking apply, and it cites the project's documents through a pgvector index.

By default the models run locally in [Ollama](https://ollama.com) on the same machine, outside the cluster:

```sh
ollama pull qwen2.5:7b          # chat model
ollama pull nomic-embed-text    # embeddings
make up PROFILES=etl,bi,ai      # the chat needs Cube (bi); etl loads the data it answers from
make forward PROFILES=etl,bi,ai # chat on http://localhost:8501
```

A new install has no data. Stop `make forward` first; `make demo-m5` installs what it needs, loads data and checks the chat
([M5 runbook](docs/runbooks/m5.md)).

### Optional: answer with Claude

The chat model can be switched to the Claude API. This is off by default, and Anthropic bills each call. Questions, retrieved
documents and query results then leave your machine. Set the key in `.env` and run `make up` again with the `ai` profile:

```sh
ANTHROPIC_API_KEY=<your key>
```

Then switch `AI_LLM_PROVIDER` to `anthropic` in the Flipt UI (http://localhost:8060, group `ai`). The next question uses it.

Ollama is still needed, because embeddings always run there. The tests use no Claude calls, so this path has not been run
against the real API.

## License

[Apache 2.0](LICENSE)
