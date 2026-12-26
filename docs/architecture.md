# Architecture

Drawn from the code after #358. The sign-in diagram changes again with the authentication tasks (#333).

## System context

The lakehouse runs on minikube on one machine. All data is synthetic, including the personal data.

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

Sources are simulated inside the cluster: an order generator, a shop REST API and a clickstream producer. What each
persona may see is under [Identity and governance](#identity-and-governance).

## Data flow

Solid arrows show where data goes, dotted arrows show metadata and control.

### Load and transform

```mermaid
flowchart LR
    gen[Order generator] -->|CSV| landing[(Landing bucket)]
    api[Shop REST API] -->|dlt, Parquet| landing
    clicks[Clickstream producer] --> rp[[Redpanda]]
    landing -->|Spark batch| bronze[(bronze)]
    rp -->|Spark streaming| bronze
    bronze -->|dbt on Trino| silver[(silver)]
    silver -->|dbt on Trino| gold[(gold)]
```

The buckets are in SeaweedFS. `bronze`, `silver` and `gold` are Iceberg tables in the Polaris catalog. Dagster orchestrates
the loads, dbt and table maintenance.

### Serve

```mermaid
flowchart LR
    tables[(silver and gold)] --> trino[Trino]
    trino --> cube[Cube semantic layer]
    cube -->|SQL API| superset[Superset dashboards]
    cube -->|REST API| chat[Chat agent]

    docs[Docs and dbt YAML] -.->|rag-index| pgv[(pgvector)]
    pgv -.->|document search| chat
    ollama[Ollama on the host] -.->|model and embeddings| chat
```

- Trino also reads `bronze` and writes the `audit` schema. The diagram shows only the path to the semantic layer.
- JupyterLab is a separate engineering path: DuckDB through Polaris, Spark Connect, and Trino.
- OpenMetadata catalogs the tables, the lineage and the PII tags (`make metadata-ingest`).

## Identity and governance

### Who signs in where

One Keycloak realm (`lakehouse`) holds the personas and the service accounts.

```mermaid
flowchart LR
    user([Persona in a browser])
    kc[Keycloak]

    subgraph uis[Sign-in through Keycloak]
        superset[Superset]
        chat[Chat]
        grafana[Grafana]
        om[OpenMetadata]
        proxyD[oauth2-proxy] --> dagster[Dagster]
        proxyJ[oauth2-proxy] --> jupyter[JupyterLab, plus its own token]
        trinoUI[Trino]
        console[Polaris Console]
    end

    user --> superset & chat & grafana & om & proxyD & proxyJ & trinoUI & console
    uis -.->|OIDC| kc
```

| UI | What limits a persona after sign-in |
|---|---|
| Superset | Realm role to Superset role; data is limited by Trino |
| Polaris Console | `data_engineer` administers the catalog, `data_scientist` reads `gold`, others are refused; Trino masks do not apply |
| Chat | `data_engineer` and `auditor` are refused; data is limited by Trino |
| Grafana | Realm role to Grafana role; `business_user` is refused |
| OpenMetadata | No persona is an admin |
| Trino | `rules.json`; `business_user` cannot sign in directly |
| Dagster | Only `data_engineer` passes the proxy; Dagster has no login of its own |
| JupyterLab | Only `data_engineer` passes the proxy; JupyterLab then asks for its token |

### How a query is authorized

```mermaid
flowchart LR
    superset[Superset] -->|SQL password, user = persona| cube[Cube]
    chat[Chat] -->|agent token for the persona, 5 min| cube
    cube -->|svc-cube token, runs as persona| trino[Trino: rules.json grants, masks, row filters]
    direct[Persona with a Trino client] -->|Keycloak login| trino
    jobs[dbt and Dagster] -->|service accounts| trino
    trino -->|pipeline principal| polaris[Polaris]
    polaris --> data[(Iceberg tables)]

    engineering[Spark, DuckDB, JupyterLab] -->|pipeline principal, no masks| polaris
    scientist[data_scientist principal] -->|gold only, no masks| polaris

    trino -.->|query events| audit[audit-writer]
    kc[Keycloak] -.->|login events| audit
    audit -.->|audit.events| trino
```

- **Masks and row filters exist only in Trino.** Spark and DuckDB read the files and bypass them, and so does anyone
  who can run code in JupyterLab, which holds the `pipeline` principal.
- **Table files are reached with credentials Polaris vends** (ADR-0014): from SeaweedFS STS, for one table, read-only or
  read-write as the principal's grants say, valid for 1 hour. So `data_scientist` reaches gold files only. A CTAS in
  Trino or Spark that runs longer than the hour fails.
- **Two static S3 keys remain.** The admin key is held by SeaweedFS, Polaris and the catalog-init job. The client key
  reaches the `landing` and `checkpoints` buckets only, and is held by Spark and the Dagster daemon.
- Polaris has its own principals. Programs sign in with client credentials; people sign in to the Polaris Console with
  Keycloak, as the principal of their user name (ADR-0016).
- Spark and DuckDB reads are not in the audit log.

## Kubernetes profiles and RAM

One minikube node in a 22 GiB Docker VM. Each profile is a Helm release in its own namespace, `lakehouse-<profile>`. `core` and
`governance` are in every install; the others are chosen with `make up PROFILES=...`. Each box shows the namespace's memory
request and limit quota in GiB.

```mermaid
flowchart TB
    subgraph always[Always installed]
        core["lakehouse-core<br/>request 5.0, limit 6.9375<br/>Postgres, Polaris and its console, Trino, SeaweedFS, overview page"]
        gov["lakehouse-governance<br/>request 3.5, limit 6<br/>Keycloak, OpenMetadata, OpenSearch, login proxies, audit writer"]
    end
    subgraph chosen[Chosen per install]
        etl["lakehouse-etl<br/>request 3.75, limit 7<br/>Dagster, Spark, Redpanda, shop API, JupyterLab"]
        bi["lakehouse-bi<br/>request 1.25, limit 2.5<br/>Cube, Superset"]
        ai["lakehouse-ai<br/>request 0.5, limit 2<br/>chat, RAG index"]
        obs["lakehouse-obs<br/>request 0.75, limit 1.75<br/>Prometheus, Grafana, exporters"]
    end
    always ~~~ chosen
```

| Installed | Requests (GiB) |
|---|---|
| Base: `core` and `governance` | 8.50 |
| All six profiles | 14.75 |

`make up` refuses a set whose requests plus 1.0 GiB for the control plane exceed the node's memory minus a 2.0 GiB margin
(19.4 GiB on the reference machine). The limit quotas add up to more than the VM, so not everything can peak at once. Ollama runs
on the host and is not counted. The figures come from `deploy/budgets.toml`, which is the source of truth.
