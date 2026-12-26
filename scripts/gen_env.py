#!/usr/bin/env python3
"""Generate a git-ignored `.env` (mode 0600) from `.env.example`; never overwrites an existing value (ADR-0003 s4).

Every variable in the template with an empty value gets a random value; a non-empty template value is kept.
Each host port in deploy/ports.toml becomes `PORT_<NAME>`,
each `[container]` port `CPORT_<NAME>`; a `${CPORT_<NAME>}` in a template default is written as that port. An existing
file only gets the port variables, LATE_SECRETS and non-secret template defaults it lacks.
Usage: gen_env.py [--example PATH] [--env PATH] [--ports-file PATH]. Exit 0 ok, 2 on usage error. Stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=(.*)$")
# Secrets no data volume was initialised with, so generating them into an existing .env cannot break a stack.
# OPENMETADATA_FERNET_KEY is the exception: an OpenMetadata database written under another key has to be recreated.
LATE_SECRETS = (
    # SeaweedFS reads its identities at start, so no volume holds this pair (ADR-0014)
    "S3_ADMIN_ACCESS_KEY",
    "S3_ADMIN_SECRET_KEY",
    "JUPYTER_TOKEN",
    "SPARK_CONNECT_TOKEN",  # Spark Connect pre-shared token (ADR-0013)
    "DAGSTER_PROXY_PASSWORD",  # the login proxy in front of the Dagster webserver (ADR-0013)
    "OPENSEARCH_PASSWORD",  # the auth proxy in front of OpenSearch (ADR-0013)
    # the Redpanda account (ADR-0013). A topic volume written without logins never gets it: it has to be recreated
    "REDPANDA_PASSWORD",
    # governance profile (ADR-0006); the databases are created by scripts/governance_db.sh with these passwords
    "KEYCLOAK_DB_PASSWORD",
    "OPENMETADATA_DB_PASSWORD",
    "OPENMETADATA_FERNET_KEY",  # OpenMetadata encrypts the credentials it stores with it (#325)
    "KEYCLOAK_CLIENT_OPENMETADATA_SECRET",  # OpenMetadata UI sign-in (#260)
    "KEYCLOAK_SVC_OM_INGEST_SECRET",  # the OpenMetadata admin of metadata-ingest
    "KEYCLOAK_ADMIN_PASSWORD",
    "KEYCLOAK_CLIENT_TRINO_SECRET",
    "KEYCLOAK_CLIENT_DAGSTER_PROXY_SECRET",
    "KEYCLOAK_CLIENT_JUPYTER_PROXY_SECRET",
    "OAUTH2_PROXY_DAGSTER_COOKIE_SECRET",
    "OAUTH2_PROXY_JUPYTER_COOKIE_SECRET",
    "KEYCLOAK_CLIENT_PORTAL_PROXY_SECRET",  # the login proxy in front of the overview page (ADR-0017)
    "OAUTH2_PROXY_PORTAL_COOKIE_SECRET",
    "TRINO_SHARED_SECRET",
    # identity and RBAC (G1): one demo password per persona, ai-agent secret, Polaris data_scientist principal
    "KEYCLOAK_PERSONA_PASSWORD_DATA_ENGINEER",
    "KEYCLOAK_PERSONA_PASSWORD_ANALYST",
    "KEYCLOAK_PERSONA_PASSWORD_REGIONAL_ANALYST",
    "KEYCLOAK_PERSONA_PASSWORD_DATA_SCIENTIST",
    "KEYCLOAK_PERSONA_PASSWORD_AUDITOR",
    "KEYCLOAK_AI_AGENT_SECRET",
    "POLARIS_DATA_SCIENTIST_CLIENT_ID",
    "POLARIS_DATA_SCIENTIST_CLIENT_SECRET",
    "KEYCLOAK_SVC_DBT_SECRET",
    "KEYCLOAK_SVC_DAGSTER_SECRET",
    "KEYCLOAK_SVC_E2E_SECRET",
    "KEYCLOAK_SVC_NOTEBOOKS_SECRET",
    # audit log (G3): the writer's Keycloak client, and the bearer secret the Trino event listener sends it
    "KEYCLOAK_SVC_AUDIT_WRITER_SECRET",
    "AUDIT_INGEST_TOKEN",
    # bi and obs profiles (ADR-0007): the Postgres roles are created by scripts/bi_obs_db.sh with these passwords
    "SUPERSET_DB_PASSWORD",
    "SUPERSET_SECRET_KEY",
    "SUPERSET_ADMIN_PASSWORD",
    "CUBE_API_SECRET",
    "CUBE_SQL_PASSWORD",
    "EXPORTER_DB_PASSWORD",
    "GRAFANA_ADMIN_PASSWORD",
    # BI identities (G4): the business_user persona, the Superset and Grafana login clients, Cube's Trino client and the
    # local Superset user OpenMetadata reads dashboards with
    "KEYCLOAK_PERSONA_PASSWORD_BUSINESS_USER",
    "KEYCLOAK_CLIENT_SUPERSET_SECRET",
    "KEYCLOAK_CLIENT_GRAFANA_SECRET",
    "KEYCLOAK_SVC_CUBE_SECRET",
    "KEYCLOAK_SVC_PROM_SECRET",  # Prometheus's Trino client (/metrics)
    "KEYCLOAK_SVC_EXPORTER_SECRET",  # dagster-exporter's Trino client
    "SUPERSET_OM_PASSWORD",
    # ai profile (ADR-0008): the rag role (created by scripts/ai_db.sh) and the agent's Cube token secret
    "RAG_DB_PASSWORD",
    "AI_AGENT_JWT_SECRET",
    "KEYCLOAK_CLIENT_CHAT_SECRET",  # the chat login client (G5)
)
USER_SUPPLIED = ("LANGSMITH_API_KEY",)  # stays empty: the user brings the key (ADR-0009 s4), never generated


def port_var(name: str, prefix: str = "PORT_") -> str:
    return prefix + name.upper().replace("-", "_")


def read_values(text: str) -> dict[str, str]:
    """Variable -> value of an env file; the last assignment wins, quotes and trailing comments are dropped."""
    out = {}
    for line in text.splitlines():
        m = ASSIGN.match(line)
        if m:
            out[m.group(1)] = m.group(2).split(" #")[0].strip().strip("\"'")
    return out


def load_ports(path: Path) -> dict[str, int]:
    """`PORT_<NAME>` -> port for every `[profiles.*]` entry; of every profile, one `.env` serves every profile."""
    with open(path, "rb") as f:
        data = tomllib.load(f)
    profiles, container = data.get("profiles", {}), data.get("container", {})
    ports = {port_var(name): port for table in profiles.values() for name, port in table.items()}
    ports |= {port_var(name, "CPORT_"): port for name, port in container.items()}
    if not ports or not all(type(p) is int and 1 <= p <= 65535 for p in ports.values()):
        raise ValueError("needs [profiles.*] tables of ports in 1..65535")
    return ports


def expand_ports(value: str, ports: dict[str, int]) -> str:
    """Replace `${CPORT_<NAME>}` with its port; an unknown name is an error, never a literal `${...}` in `.env`."""

    def sub(m: re.Match) -> str:
        if m.group(1) not in ports:
            raise ValueError(f"{m.group(1)} is not a [container] port of ports.toml")
        return str(ports[m.group(1)])

    return re.sub(r"\$\{(CPORT_[A-Z0-9_]+)\}", sub, value)


def assignments(values: dict) -> str:
    return "".join(f"{name}={value}\n" for name, value in values.items())


def random_value(name: str) -> str:
    if name.endswith("FERNET_KEY"):
        return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()  # a Fernet key is 32 bytes in base64
    # hex: safe in JDBC URLs, JSON and shell; S3 access key is 20 chars, everything else 32 or 48
    if name.endswith("COOKIE_SECRET"):
        return secrets.token_hex(16)  # oauth2-proxy needs exactly 16, 24 or 32 bytes: 32 hex characters
    return secrets.token_hex(10 if name.endswith(("CLIENT_ID", "ACCESS_KEY")) else 24)


def add_missing(env: Path, ports: dict[str, int], defaults: dict[str, str] | None = None) -> None:
    """Append the port variables, late secrets and non-secret template defaults `env` lacks (or has empty)."""
    text = env.read_text()
    values = read_values(text)
    defaults = defaults or {}
    missing = {name: str(port) for name, port in ports.items() if not values.get(name)}
    missing |= {name: random_value(name) for name in LATE_SECRETS if not values.get(name)}
    missing |= {name: v for name, v in defaults.items() if not values.get(name)}
    for name, port in ports.items():
        if name not in missing and values[name] != str(port):
            print(f"{env}: {name}={values[name]} kept (ports.toml: {port})")
    if not missing:
        print(f"{env} exists: left untouched")
        return
    with open(env, "a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + assignments(missing))
    print(f"{env}: added {', '.join(missing)}")


def generate(example: str, ports: dict[str, int] | None = None) -> str:
    out = []
    for line in example.splitlines():
        m = LINE.match(line)
        if m and not m.group(2).strip() and m.group(1) not in USER_SUPPLIED:
            line = f"{m.group(1)}={random_value(m.group(1))}"
        elif m:
            line = f"{m.group(1)}={expand_ports(m.group(2), ports or {})}"
        out.append(line)
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--example", type=Path, default=ROOT / ".env.example")
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    p.add_argument("--ports-file", type=Path, default=ROOT / "deploy" / "ports.toml")
    a = p.parse_args(argv)
    try:
        ports = load_ports(a.ports_file)
    except (OSError, ValueError) as e:
        print(f"gen_env: cannot use {a.ports_file}: {e}", file=sys.stderr)
        return 2
    try:
        example = a.example.read_text()
        text = generate(example, ports)
        defaults = {k: expand_ports(v, ports) for k, v in read_values(example).items() if v}
    except (OSError, ValueError) as e:
        print(f"gen_env: cannot use {a.example}: {e}", file=sys.stderr)
        return 2
    try:
        fd = os.open(a.env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            add_missing(a.env, ports, defaults)
        except (OSError, UnicodeDecodeError) as e:
            print(f"gen_env: cannot update {a.env}: {e}", file=sys.stderr)
            return 2
        return 0
    with os.fdopen(fd, "w") as f:
        f.write(text + assignments(ports))
    print(f"{a.env} created (mode 0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
