"""Which secret keys of `.env` each workload gets (F1, docs/research/0009): one Secret `lakehouse-<workload>` per entry,
in the namespace of its profile. A workload that is not listed gets none; `TRINO_CLIENTS` also get the certificate."""

from __future__ import annotations

# the client key: landing and checkpoints only. The admin key is Polaris's and catalog-init's (ADR-0014)
S3 = ("S3_ACCESS_KEY", "S3_SECRET_KEY")
S3_ADMIN = ("S3_ADMIN_ACCESS_KEY", "S3_ADMIN_SECRET_KEY")
PIPELINE = ("POLARIS_PIPELINE_CLIENT_SECRET",)
DAGSTER_PROXY = ("DAGSTER_PROXY_PASSWORD",)  # the webserver's login proxy and its three clients
OPENSEARCH = ("OPENSEARCH_PASSWORD",)  # the auth proxy and its one client, OpenMetadata
SPARK_CONNECT = ("SPARK_CONNECT_TOKEN",)  # the server and its two clients
# the broker and its clients; the spark server gets it from dagster-daemon inside the stream's options
REDPANDA = ("REDPANDA_PASSWORD",)
# scripts/bi_obs_db.sh creates both roles, in the bi and in the obs Job
BI_OBS_DB = ("POSTGRES_PASSWORD", "SUPERSET_DB_PASSWORD", "EXPORTER_DB_PASSWORD")
SUPERSET = ("SUPERSET_SECRET_KEY", "SUPERSET_DB_PASSWORD", "KEYCLOAK_CLIENT_SUPERSET_SECRET")

WORKLOAD_SECRETS: dict[str, dict[str, tuple[str, ...]]] = {
    "cert-manager": {},  # none, and no lakehouse-env: it reads nothing of .env
    "core": {
        "postgres": ("POSTGRES_PASSWORD", "POLARIS_DB_PASSWORD", "DAGSTER_DB_PASSWORD"),
        "polaris-bootstrap": ("POLARIS_ROOT_CLIENT_SECRET",),
        "polaris-catalog-init": (
            "POLARIS_ROOT_CLIENT_SECRET",
            "POLARIS_DATA_SCIENTIST_CLIENT_SECRET",
            *PIPELINE,
            *S3_ADMIN,
        ),
        "flipt": ("FLIPT_API_TOKEN",),
        "trino": (*PIPELINE, "KEYCLOAK_CLIENT_TRINO_SECRET", "TRINO_SHARED_SECRET", "AUDIT_INGEST_TOKEN"),
    },
    "etl": {
        "spark": (*PIPELINE, *S3, *SPARK_CONNECT),
        "dagster-daemon": (
            "DAGSTER_DB_PASSWORD",
            "KEYCLOAK_SVC_DAGSTER_SECRET",
            "KEYCLOAK_SVC_DBT_SECRET",
            *PIPELINE,
            *S3,
            *SPARK_CONNECT,
            *REDPANDA,
        ),
        "redpanda": REDPANDA,
        "clickstream-producer": REDPANDA,
        "dagster-webserver": ("DAGSTER_DB_PASSWORD", *DAGSTER_PROXY),
        "jupyterlab": ("JUPYTER_TOKEN", "KEYCLOAK_SVC_NOTEBOOKS_SECRET", *PIPELINE, *SPARK_CONNECT),
    },
    "governance": {
        "governance-db": ("POSTGRES_PASSWORD", "KEYCLOAK_DB_PASSWORD", "OPENMETADATA_DB_PASSWORD"),
        # the realm import sets every client secret and persona password of deploy/config/keycloak/realm.json
        "keycloak": (
            "KEYCLOAK_ADMIN_PASSWORD",
            "KEYCLOAK_DB_PASSWORD",
            "KEYCLOAK_AI_AGENT_SECRET",
            "KEYCLOAK_CLIENT_CHAT_SECRET",
            "KEYCLOAK_CLIENT_DAGSTER_PROXY_SECRET",
            "KEYCLOAK_CLIENT_FLIPT_PROXY_SECRET",
            "KEYCLOAK_CLIENT_GRAFANA_SECRET",
            "KEYCLOAK_CLIENT_JUPYTER_PROXY_SECRET",
            "KEYCLOAK_CLIENT_OPENMETADATA_SECRET",
            "KEYCLOAK_CLIENT_PORTAL_PROXY_SECRET",
            "KEYCLOAK_CLIENT_SUPERSET_SECRET",
            "KEYCLOAK_CLIENT_TRINO_SECRET",
            "KEYCLOAK_PERSONA_PASSWORD_ANALYST",
            "KEYCLOAK_PERSONA_PASSWORD_AUDITOR",
            "KEYCLOAK_PERSONA_PASSWORD_BUSINESS_USER",
            "KEYCLOAK_PERSONA_PASSWORD_DATA_ENGINEER",
            "KEYCLOAK_PERSONA_PASSWORD_DATA_SCIENTIST",
            "KEYCLOAK_PERSONA_PASSWORD_REGIONAL_ANALYST",
            "KEYCLOAK_SVC_AUDIT_WRITER_SECRET",
            "KEYCLOAK_SVC_CUBE_SECRET",
            "KEYCLOAK_SVC_DAGSTER_SECRET",
            "KEYCLOAK_SVC_DBT_SECRET",
            "KEYCLOAK_SVC_E2E_SECRET",
            "KEYCLOAK_SVC_EXPORTER_SECRET",
            "KEYCLOAK_SVC_NOTEBOOKS_SECRET",
            "KEYCLOAK_SVC_OM_INGEST_SECRET",
            "KEYCLOAK_SVC_PROM_SECRET",
        ),
        "openmetadata": ("OPENMETADATA_DB_PASSWORD", "OPENMETADATA_FERNET_KEY", *OPENSEARCH),
        "opensearch": OPENSEARCH,
        "oauth2-proxy-dagster": DAGSTER_PROXY,
        "audit-writer": ("AUDIT_INGEST_TOKEN", "KEYCLOAK_SVC_AUDIT_WRITER_SECRET"),
        "openmetadata-ingestion": (
            "KEYCLOAK_SVC_E2E_SECRET",
            "KEYCLOAK_SVC_OM_INGEST_SECRET",
            "SUPERSET_OM_PASSWORD",
            *DAGSTER_PROXY,
        ),
    },
    "bi": {
        "bi-db": BI_OBS_DB,
        "cube": ("CUBE_API_SECRET", "CUBE_SQL_PASSWORD", "KEYCLOAK_SVC_CUBE_SECRET", "AI_AGENT_JWT_SECRET"),
        "superset-init": (*SUPERSET, "SUPERSET_ADMIN_PASSWORD", "SUPERSET_OM_PASSWORD", "CUBE_SQL_PASSWORD"),
        "superset": SUPERSET,
    },
    "ai": {
        "ai-db": ("POSTGRES_PASSWORD", "RAG_DB_PASSWORD"),
        "rag-index": ("RAG_DB_PASSWORD",),
        # the two API keys are the user's own and optional
        "chat": (
            "RAG_DB_PASSWORD",
            "AI_AGENT_JWT_SECRET",
            "KEYCLOAK_CLIENT_CHAT_SECRET",
            "LANGSMITH_API_KEY",
            "ANTHROPIC_API_KEY",
        ),
    },
    "obs": {
        "obs-db": BI_OBS_DB,
        "grafana": ("KEYCLOAK_CLIENT_GRAFANA_SECRET",),
        "postgres-exporter": ("EXPORTER_DB_PASSWORD",),
        "dagster-exporter": ("KEYCLOAK_SVC_EXPORTER_SECRET", *DAGSTER_PROXY),
    },
}

# profiles with a pod that verifies Trino's certificate; core holds the server's key pair (Secret trino-cert) instead
TRINO_CLIENTS = ("etl", "governance", "bi", "obs")


def secret_name(workload: str) -> str:
    return f"lakehouse-{workload}"
