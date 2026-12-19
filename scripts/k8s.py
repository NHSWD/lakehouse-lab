#!/usr/bin/env python3
"""Kubernetes (minikube) driver behind the `make k8s-*` targets (ADR-0010). Stdlib only; `python3 -I scripts/k8s.py`.

Every kubectl, helm and minikube call is pinned to the context `minikube`; any other context, or a node not named
`minikube`, is refused before anything is changed (`require_minikube`). Secrets are native Secrets rendered here from
`.env`; they never enter Git, Helm values or release history.

Subcommands: doctor, deps, up --profiles, forward, smoke --profiles, down, reset (needs CONFIRM=yes in the environment).
"""

from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from collections.abc import Callable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTEXT = "minikube"
COMPOSE_PREFIX = "lakehouse-"  # Compose project name; the minikube node container is not matched
NODE = "minikube"
RENAMED = {"seaweedfs-s3": "core"}  # Compose hostnames that name a chart Service, not a Compose service (ADR-0010 s4)
SUPPORTED = ("core", "etl", "governance", "bi", "ai", "obs")
GIB = 2**30
MIB = 2**20
NS_PREFIX = "lakehouse-"
SECRET_KEY_RE = re.compile(r"(SECRET|PASSWORD|TOKEN|_KEY)(_|$)")
IMAGES = {  # tag -> (build context, dockerfile), relative to the repo root; the profile that needs it
    "lakehouse/postgres:17.12-pgvector0.8.7": ("deploy/compose/postgres", "deploy/compose/postgres/Dockerfile", "core"),
    "lakehouse/spark:4.1.4-iceberg1.12.0": ("deploy/compose/spark", "deploy/compose/spark/Dockerfile", "etl"),
    "lakehouse/dagster:1.13.33": (".", "deploy/compose/dagster/Dockerfile", "etl"),
    "lakehouse/jupyterlab:4.6.7": ("deploy/compose/jupyter", "deploy/compose/jupyter/Dockerfile", "etl"),
    "lakehouse/superset:6.1.0": ("deploy/compose/superset", "deploy/compose/superset/Dockerfile", "bi"),
    "lakehouse/ai:1": ("deploy/compose/ai", "deploy/compose/ai/Dockerfile", "ai"),
    "lakehouse/dagster-exporter:0.1.0": (
        "deploy/compose/dagster-exporter",
        "deploy/compose/dagster-exporter/Dockerfile",
        "obs",
    ),
}
# host port name (deploy/ports.toml) -> (profile, Service, container port name); the container port is CPORT_<same name>
FORWARDS = {
    "seaweedfs-master": ("core", "seaweedfs"),
    "seaweedfs-volume": ("core", "seaweedfs"),
    "seaweedfs-filer": ("core", "seaweedfs"),
    "seaweedfs-s3": ("core", "seaweedfs-s3"),
    "polaris-api": ("core", "polaris"),
    "polaris-mgmt": ("core", "polaris-mgmt"),
    "trino": ("core", "trino"),
    "trino-https": ("core", "trino"),
    "postgres": ("core", "postgres"),
    "dagster": ("etl", "dagster-webserver"),
    "spark-ui": ("etl", "spark"),
    "jupyterlab": ("etl", "jupyterlab"),
    "keycloak": ("governance", "keycloak"),
    "openmetadata": ("governance", "openmetadata"),
    "oauth2-proxy-dagster": ("governance", "oauth2-proxy-dagster"),
    "oauth2-proxy-jupyter": ("governance", "oauth2-proxy-jupyter"),
    "superset": ("bi", "superset"),
    "cube-api": ("bi", "cube"),
    "chat": ("ai", "chat"),
    "prometheus": ("obs", "prometheus"),
    "grafana": ("obs", "grafana"),
}
CONTAINER_KEY = {
    "oauth2-proxy-dagster": "oauth2-proxy",
    "oauth2-proxy-jupyter": "oauth2-proxy",
}  # ports.toml [container]  # noqa: E501
DB_SCRIPTS = {  # profile -> script whose heredoc SQL bootstraps the roles and databases (single source with Compose)
    "governance": "governance_db.sh",
    "bi": "bi_obs_db.sh",
    "obs": "bi_obs_db.sh",
    "ai": "ai_db.sh",
}
HOST_OLLAMA = "host.minikube.internal"  # the host from a minikube pod; Compose uses host.docker.internal

# runner(argv, input_text, timeout) -> (returncode, stdout, stderr)
Runner = Callable[[Sequence[str], "str | None", int], "tuple[int, str, str]"]


class Refused(Exception):
    pass


def run(argv: Sequence[str], stdin: str | None = None, timeout: int = 900) -> tuple[int, str, str]:
    try:
        p = subprocess.run(list(argv), input=stdin, capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, "", f"{argv[0]}: not installed"
    except subprocess.TimeoutExpired:
        return 124, "", f"{argv[0]}: timed out after {timeout}s"
    return p.returncode, p.stdout, p.stderr


# ---- pure functions (unit tested) ----


def normalize_profiles(raw: str) -> list[str]:
    names = [p for p in re.split(r"[,\s]+", raw.strip()) if p]
    for p in names:
        if not re.fullmatch(r"[a-z][a-z0-9-]*", p):
            raise Refused(f"invalid profile name {p!r}")
        if p not in SUPPORTED:
            raise Refused(f"profile {p!r} is not available on Kubernetes yet (supported: {', '.join(SUPPORTED)})")
    return ["core"] + [p for p in SUPPORTED if p != "core" and p in names]


def require_minikube(contexts: Sequence[str], nodes: Sequence[str]) -> None:
    """The only guard that matters for safety: nothing runs against a cluster that is not the local minikube."""
    if CONTEXT not in contexts:
        raise Refused(f"kubectl context {CONTEXT!r} does not exist (run make k8s-up to start minikube)")
    if list(nodes) != [NODE]:
        raise Refused(f"context {CONTEXT!r} points at nodes {list(nodes)}, expected exactly [{NODE!r}]; refusing")


def ns(profile: str) -> str:
    return NS_PREFIX + profile


def quantity_mi(gib: float) -> str:
    return f"{math.ceil(gib * 1024)}Mi"


def render_namespace(profile: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": ns(profile),
            "labels": {"lakehouse/profile": profile, "app.kubernetes.io/part-of": "lab"},
        },
    }


def render_quota(profile: str, budgets: dict) -> dict:
    """limits.memory = [profiles] (ADR-0002), requests.memory = [k8s.requests] (ADR-0010 s7)."""
    return {
        "apiVersion": "v1",
        "kind": "ResourceQuota",
        "metadata": {"name": "budget", "namespace": ns(profile)},
        "spec": {
            "hard": {
                "limits.memory": quantity_mi(budgets["profiles"][profile]),
                "requests.memory": quantity_mi(budgets["k8s"]["requests"][profile]),
            }
        },
    }


def render_limitrange(profile: str, budgets: dict) -> dict:
    mn = budgets["k8s"]["request_min_mib"]
    return {
        "apiVersion": "v1",
        "kind": "LimitRange",
        "metadata": {"name": "budget", "namespace": ns(profile)},
        "spec": {
            "limits": [{"type": "Container", "defaultRequest": {"memory": f"{mn}Mi"}, "default": {"memory": "256Mi"}}]
        },
    }


def budget_guard(profiles: Sequence[str], budgets: dict, mem_total_bytes: int) -> None:
    """sum(requests) + control plane <= MemTotal - margin (ADR-0010 s7); minikube reports the VM as allocatable."""
    k = budgets["k8s"]
    need = sum(k["requests"][p] for p in profiles) + k["control_plane_gib"]
    have = mem_total_bytes / GIB - k["margin_gib"]
    if need > have:
        raise Refused(
            f"memory requests {need:.2f} GiB (incl. control plane) exceed {have:.2f} GiB "
            f"(MemTotal {mem_total_bytes / GIB:.2f} GiB - margin {k['margin_gib']} GiB); start fewer profiles"
        )


def is_secret_key(name: str) -> bool:
    return bool(SECRET_KEY_RE.search(name)) and not name.startswith(("PORT_", "CPORT_")) and not name.endswith("_URL")


def derived_env(values: dict[str, str], profiles: Sequence[str]) -> dict[str, str]:
    """Values Compose computes in the service definitions; here they are plain ConfigMap keys of the same names."""
    realm = values.get("KEYCLOAK_REALM", "")
    cp = lambda n: values[f"CPORT_{n}"]  # noqa: E731
    out = {
        "DAGSTER_GRPC_PORT": cp("DAGSTER_GRPC"),
        "SPARK_UI_PORT": cp("SPARK_UI"),
        "SPARK_CONNECT_PORT": cp("SPARK_CONNECT"),
        "TRINO_HTTP_PORT": cp("TRINO"),
        "TRINO_HTTPS_PORT": cp("TRINO_HTTPS"),
        "TRINO_TLS_PORT": cp("TRINO_HTTPS"),
        "TRINO_CA": "/etc/trino-tls/trino.pem",
        "TRINO_AUTH": "none",
        "KEYCLOAK_TOKEN_URL": f"http://keycloak:{values.get('CPORT_KEYCLOAK', '8080')}/realms/{realm}"
        "/protocol/openid-connect/token",
    }
    out["BI_SSO"] = "false"
    if "governance" in profiles:
        out["TRINO_AUTH"] = "oauth2"
        out["BI_SSO"] = "true"
    if values.get("OLLAMA_URL"):
        out["OLLAMA_URL"] = values["OLLAMA_URL"].replace("host.docker.internal", HOST_OLLAMA)
    return {k: v for k, v in out.items() if v is not None}


def split_env(values: dict[str, str], profiles: Sequence[str]) -> tuple[dict[str, str], dict[str, str]]:
    merged = {**values, **derived_env(values, profiles)}
    plain = {k: v for k, v in merged.items() if not is_secret_key(k)}
    secret = {k: v for k, v in merged.items() if is_secret_key(k)}
    return plain, secret


def one_shot(svc: dict) -> bool:
    return svc.get("restart") == "no" or svc.get("scale") == 0 or "healthcheck" not in svc


def alias_map(compose: dict, profiles: Sequence[str]) -> dict[str, dict[str, str]]:
    """namespace profile -> {Compose service name: owning profile} for each long-running service of another profile.
    Rendered as ExternalName Services, so each Compose URL in .env resolves in every namespace (ADR-0010 s4)."""
    owner: dict[str, str] = dict(RENAMED)
    for name, svc in compose.get("services", {}).items():
        own = [p for p in svc.get("profiles", []) if p in profiles]
        if own and not one_shot(svc):
            owner[name] = own[0]
    return {p: {n: o for n, o in sorted(owner.items()) if o != p} for p in profiles}


def render_alias(name: str, owner: str, target_profile: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": {
            "name": name,
            "namespace": ns(target_profile),
            "labels": {"app.kubernetes.io/part-of": "lab", "lakehouse/alias": "external-name"},
        },
        "spec": {"type": "ExternalName", "externalName": f"{name}.{ns(owner)}.svc.cluster.local"},
    }


def render_configmap(name: str, namespace: str, data: dict[str, str]) -> dict:
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": name, "namespace": namespace}, "data": data}


def render_secret(name: str, namespace: str, data: dict[str, str]) -> dict:
    enc = {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "Opaque",
        "data": enc,
    }


def s3_identities(values: dict[str, str]) -> str:
    ident = {
        "identities": [
            {
                "name": "lab",
                "credentials": [{"accessKey": values["S3_ACCESS_KEY"], "secretKey": values["S3_SECRET_KEY"]}],
                "actions": ["Admin", "Read", "Write", "List", "Tagging"],
            }
        ]
    }
    return json.dumps(ident)


def repo_config(chart_files: Sequence[Path]) -> str:
    """A project-local helm repositories.yaml from the https repositories in the Chart.yaml files; the user's global
    helm config is never touched."""
    urls = sorted({m for f in chart_files for m in re.findall(r"repository:\s*(https?://\S+)", f.read_text())})
    lines = ['apiVersion: ""', 'generated: "2026-01-01T00:00:00Z"', "repositories:"]
    for u in urls:
        name = re.sub(r"[^a-z0-9]+", "-", u.split("://", 1)[1].lower()).strip("-")
        lines += [f"  - name: {name}", f"    url: {u}"]
    return "\n".join(lines) + "\n"


def tree_files(root: Path, patterns: Sequence[str], prefix: str = "") -> dict[str, str]:
    """ConfigMap data from files: a ConfigMap key cannot hold a slash, so a path is written with "--" for each "/" (the
    init container `unflatten` of the chart values copies the tree back)."""
    out: dict[str, str] = {}
    for pat in patterns:
        for f in sorted(root.glob(pat)):
            if not f.is_file() or "__pycache__" in f.parts:
                continue
            rel = f.relative_to(root).as_posix()
            if "--" in rel:
                raise Refused(f"{rel}: a path with '--' cannot be a ConfigMap key")
            out[(prefix + rel).replace("/", "--")] = f.read_text()
    return out


def db_bootstrap(script: str) -> dict[str, str]:
    """The heredoc SQL of scripts/*_db.sh, one ConfigMap key per psql call: '<n>-<database>.sql'."""
    found = re.findall(r"--dbname (\w+)'\s*<<'SQL'\n(.*?)\nSQL\n", script, re.S)
    if not found:
        raise Refused("no psql heredoc found in the database script")
    return {f"{i}-{db}.sql": sql + "\n" for i, (db, sql) in enumerate(found, 1)}


def fill(text: str, values: dict[str, str]) -> str:
    """Replace ${NAME} placeholders (Prometheus has no environment expansion of its own)."""
    return re.sub(r"\$\{([A-Z0-9_]+)\}", lambda m: values[m.group(1)] if m.group(1) in values else m.group(0), text)


def read_env(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if m:
            out[m.group(1)] = m.group(2).split(" #")[0].strip().strip("\"'")
    return out


# ---- cluster operations ----


class Cluster:
    def __init__(self, runner: Runner = run, root: Path = ROOT):
        self.run, self.root = runner, root
        self.budgets = tomllib.loads((root / "deploy" / "budgets.toml").read_text())
        self.state = root / ".k8s" / "images.json"

    # every external command goes through one of these three, each pinned to the minikube context
    def kubectl(self, *args: str, stdin: str | None = None, timeout: int = 900) -> str:
        rc, out, err = self.run(["kubectl", "--context", CONTEXT, *args], stdin, timeout)
        if rc:
            raise Refused(f"kubectl {' '.join(args[:4])}: {err.strip()[-400:] or out.strip()[-400:]}")
        return out

    def pin_recreate(self) -> None:
        """Upstream polaris and trino charts roll with a surge pod; one more pod exceeds the quota. Use Recreate."""
        patch = '{"spec":{"strategy":{"type":"Recreate","rollingUpdate":null}}}'
        for name in ("polaris", "trino-coordinator"):
            try:
                self.kubectl("-n", ns("core"), "patch", "deployment", name, "--type=merge", "-p", patch)
            except Refused:
                pass  # not installed yet

    def helm(self, *args: str, timeout: int = 1200) -> str:
        rc, out, err = self.run(["helm", "--kube-context", CONTEXT, *args], None, timeout)
        if rc:
            raise Refused(f"helm {' '.join(args[:3])}: {err.strip()[-600:]}")
        return out

    def minikube(self, *args: str, timeout: int = 900) -> str:
        rc, out, err = self.run(["minikube", "-p", CONTEXT, *args], None, timeout)
        if rc:
            raise Refused(f"minikube {' '.join(args[:3])}: {err.strip()[-400:] or out.strip()[-400:]}")
        return out

    def guard(self) -> None:
        rc, out, _ = self.run(["kubectl", "config", "get-contexts", "-o", "name"], None, 30)
        contexts = out.split() if rc == 0 else []
        nodes: list[str] = []
        if CONTEXT in contexts:
            rc, out, _ = self.run(
                ["kubectl", "--context", CONTEXT, "get", "nodes", "-o", "name", "--request-timeout=10s"], None, 30
            )
            nodes = [n.removeprefix("node/") for n in out.split()] if rc == 0 else []
        require_minikube(contexts, nodes)

    def apply(self, *objs: dict) -> None:
        # server-side: the rag-corpus ConfigMap is larger than the 256 KiB annotation client-side apply would add
        if not objs:  # core alone has no cross-namespace aliases, and kubectl rejects an empty List
            return
        self.kubectl(
            "apply",
            "--server-side",
            "--force-conflicts",
            "--field-manager=lakehouse-k8s",
            "-f",
            "-",
            stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": list(objs)}),
        )

    def mem_total(self) -> int:
        node = json.loads(self.kubectl("get", "node", NODE, "-o", "json"))
        v = node["status"]["capacity"]["memory"]
        return int(v[:-2]) * 1024 if v.endswith("Ki") else int(v)

    def compose_config(self) -> dict:
        env = {**os.environ, "COMPOSE_ENV_FILES": self.env_file(), "TRINO_AUTH": "none", "BI_SSO": "false"}
        p = subprocess.run(
            [
                "docker",
                "compose",
                "-f",
                str(self.root / "deploy/compose/docker-compose.yml"),
                "--profile",
                "*",
                "config",
                "--format",
                "json",
            ],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        if p.returncode:
            raise Refused(f"docker compose config: {p.stderr.strip()[-300:]}")
        return json.loads(p.stdout)

    def env_file(self) -> str:
        return os.environ.get("LAKEHOUSE_ENV_FILE") or str(self.root / ".env")

    # ---- commands ----

    def node_cpus(self) -> int:
        """`[k8s] node_cpus`, capped at Docker's CPU count: minikube refuses to ask for more (4 on the CI runner)."""
        want = self.budgets["k8s"]["node_cpus"]
        rc, out, _ = self.run(["docker", "info", "--format", "{{.NCPU}}"], None, 30)
        have = out.strip()
        return min(want, int(have)) if rc == 0 and have.isdigit() and int(have) > 0 else want

    def start_minikube(self) -> None:
        rc, out, _ = self.run(["minikube", "-p", CONTEXT, "status", "-f", "{{.Host}}"], None, 60)
        if rc == 0 and out.strip() == "Running":
            return
        cpus = self.node_cpus()
        print(f"starting minikube (docker driver, {cpus} cpus)")
        self.minikube(
            "start",
            "--driver=docker",
            f"--cpus={cpus}",
            "--memory=no-limit",
            "--kubernetes-version=v1.35.1",
            "--wait=all",
            timeout=1200,
        )

    def enable_metrics(self) -> None:
        """metrics-server (a minikube addon, off on a new cluster): `kubectl top` and the RAM checks read it."""
        self.minikube("addons", "enable", "metrics-server", timeout=300)

    def sync_images(self, profiles: Sequence[str]) -> list[str]:
        """Build with the host Docker (BuildKit reads Dockerfile.dockerignore), load into the node; returns changed."""
        state = json.loads(self.state.read_text()) if self.state.exists() else {}
        changed = []
        for tag, (ctx, dockerfile, prof) in IMAGES.items():
            if prof not in profiles:
                continue
            rc, _, err = self.run(
                ["docker", "build", "-t", tag, "-f", str(self.root / dockerfile), str(self.root / ctx)], None, 3600
            )
            if rc:
                raise Refused(f"docker build {tag}: {err.strip()[-400:]}")
            _, image_id, _ = self.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], None, 30)
            image_id = image_id.strip()
            if state.get(tag) != image_id or not self.in_node(tag):
                self.minikube("image", "load", tag)
                if tag in state:
                    changed.append(tag)
                state[tag] = image_id
        self.state.parent.mkdir(parents=True, exist_ok=True)
        self.state.write_text(json.dumps(state, indent=1))
        return changed

    def in_node(self, tag: str) -> bool:
        rc, out, _ = self.run(["minikube", "-p", CONTEXT, "image", "ls"], None, 60)
        return rc == 0 and any(
            line.strip().endswith(tag.split("@")[0]) or line.strip() == tag for line in out.splitlines()
        )

    def trino_config(self, src: Path, values: dict) -> Path:
        """Trino config with the ports resolved: the chart health-check script reads them from the file."""
        text = src.read_text()
        for var, key in (("TRINO_HTTP_PORT", "CPORT_TRINO"), ("TRINO_HTTPS_PORT", "CPORT_TRINO_HTTPS")):
            text = text.replace("${ENV:" + var + "}", values[key])
        out = self.root / ".k8s" / "trino-config.properties"
        out.parent.mkdir(exist_ok=True)
        out.write_text(text)
        return out

    def config_objects(self, profiles: Sequence[str]) -> list[dict]:
        values = read_env(Path(self.env_file()))
        plain, secret = split_env(values, profiles)
        comp = self.root / "deploy" / "compose"
        tls = comp / "trino" / "tls" / "trino.pem"
        mode = "oauth2" if "governance" in profiles else "none"
        objs: list[dict] = []
        for p in profiles:
            n = ns(p)
            objs += [render_configmap("lakehouse-env", n, plain), render_secret("lakehouse-secrets", n, secret)]
            if tls.exists():
                objs.append(render_secret("trino-tls", n, {"trino.pem": tls.read_text()}))
        n = ns("core")
        txt = lambda path: path.read_text()  # noqa: E731
        t = comp / "trino"
        objs += [
            render_configmap(
                "trino-config",
                n,
                {
                    "config.properties": txt(t / f"config.{mode}.properties"),
                    "access-control.properties": txt(t / f"access-control.{mode}.properties"),
                    "jvm.config": txt(t / "jvm.config"),
                    "node.properties": txt(t / "node.properties"),
                    "http-event-listener.properties": txt(t / "http-event-listener.properties"),
                    "rules.json": txt(t / "rules.json"),
                },
            ),
            render_configmap(
                "polaris-scripts",
                n,
                {
                    "bootstrap.sh": txt(comp / "polaris/bootstrap.sh"),
                    "catalog-init.sh": txt(comp / "polaris/catalog-init.sh"),
                },
            ),
            render_configmap("postgres-init", n, {"init.sh": txt(comp / "postgres/init.sh")}),
            render_secret(
                "polaris-persistence",
                n,
                {"username": "polaris", "password": values["POLARIS_DB_PASSWORD"], "jdbcUrl": values["POLARIS_DB_URL"]},
            ),
            render_secret(
                "polaris-storage",
                n,
                {"awsAccessKeyId": values["S3_ACCESS_KEY"], "awsSecretAccessKey": values["S3_SECRET_KEY"]},
            ),
            render_secret("seaweedfs-s3-config", n, {"seaweedfs_s3_config": s3_identities(values)}),
        ]
        if "etl" in profiles:
            objs += [
                render_configmap(
                    "dagster-config",
                    ns("etl"),
                    {
                        "dagster.yaml": txt(comp / "dagster/dagster.yaml"),
                        "workspace.yaml": txt(comp / "dagster/workspace.yaml"),
                    },
                ),
                render_configmap("spark-scripts", ns("etl"), {"entrypoint.sh": txt(comp / "spark/entrypoint.sh")}),
            ]
        objs += self.profile_objects(profiles, values, comp, txt)
        return objs

    def profile_objects(self, profiles: Sequence[str], values: dict[str, str], comp: Path, txt) -> list[dict]:
        """ConfigMaps and Secrets of governance, bi, ai and obs; one per Compose bind mount or env interpolation."""
        root, objs = self.root, []
        for p in profiles:
            if p in DB_SCRIPTS:
                sql = db_bootstrap(txt(root / "scripts" / DB_SCRIPTS[p]))
                objs.append(render_configmap("db-bootstrap", ns(p), sql))
        if "governance" in profiles:
            n = ns("governance")
            realm = values["KEYCLOAK_REALM"]
            common = {
                "OAUTH2_PROXY_PROVIDER": "keycloak-oidc",
                "OAUTH2_PROXY_HTTP_ADDRESS": f"0.0.0.0:{values['CPORT_OAUTH2_PROXY']}",
                "OAUTH2_PROXY_SKIP_OIDC_DISCOVERY": "true",
                "OAUTH2_PROXY_OIDC_ISSUER_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}",
                "OAUTH2_PROXY_LOGIN_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}"
                "/protocol/openid-connect/auth",
                "OAUTH2_PROXY_REDEEM_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                "/protocol/openid-connect/token",
                "OAUTH2_PROXY_OIDC_JWKS_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                "/protocol/openid-connect/certs",
                "OAUTH2_PROXY_EMAIL_DOMAINS": "*",
                "OAUTH2_PROXY_INSECURE_OIDC_ALLOW_UNVERIFIED_EMAIL": "true",
                "OAUTH2_PROXY_COOKIE_SECURE": "false",
                "OAUTH2_PROXY_SKIP_PROVIDER_BUTTON": "true",
                "OAUTH2_PROXY_CODE_CHALLENGE_METHOD": "S256",
                "OAUTH2_PROXY_WHITELIST_DOMAINS": "localhost",
            }
            for who, upstream, secret, cookie, extra in (
                ("dagster", f"http://dagster-webserver:{values['CPORT_DAGSTER']}", "DAGSTER", "DAGSTER", {}),
                (
                    "jupyter",
                    f"http://jupyterlab:{values['CPORT_JUPYTERLAB']}",
                    "JUPYTER",
                    "JUPYTER",
                    {"OAUTH2_PROXY_PASS_ACCESS_TOKEN": "false"},
                ),
            ):
                name = f"oauth2-proxy-{who}"
                env = {
                    **common,
                    "OAUTH2_PROXY_COOKIE_NAME": f"_oauth2_proxy_{who}",
                    "OAUTH2_PROXY_REDIRECT_URL": f"http://localhost:{values['PORT_OAUTH2_PROXY_' + secret]}/oauth2/callback",  # noqa: E501
                    "OAUTH2_PROXY_UPSTREAMS": upstream,
                    **extra,
                }
                objs += [
                    render_configmap(f"{name}-env", n, env),
                    render_secret(
                        name,
                        n,
                        {
                            "client-id": name,
                            "client-secret": values[f"KEYCLOAK_CLIENT_{secret}_PROXY_SECRET"],
                            "cookie-secret": values[f"OAUTH2_PROXY_{cookie}_COOKIE_SECRET"],
                        },
                    ),
                ]
            objs += [
                render_configmap("keycloak-realm", n, {"realm.json": txt(comp / "keycloak/realm.json")}),
                render_configmap("audit-writer-code", n, {"audit_writer.py": txt(root / "governance/audit_writer.py")}),
            ]
        if "bi" in profiles:
            n = ns("bi")
            objs += [
                render_configmap("cube-conf", n, {"cube.js": txt(comp / "cube/cube.js")}),
                render_configmap("cube-model", n, tree_files(root / "semantic", ["model/**/*"])),
                render_configmap("superset-assets", n, tree_files(comp / "superset" / "assets", ["**/*"])),
                render_configmap("superset-code", n, {"import_assets.py": txt(comp / "superset/import_assets.py")}),
            ]
        if "ai" in profiles:
            n = ns("ai")
            code = {**tree_files(root, ["ai/**/*.py", "apps/chat/**/*"])}
            corpus = tree_files(
                root,
                ["docs/adr/*.md", "docs/runbooks/*.md", "governance/README.md", "transform/models/**/*.yml"]
                + ["transform/snapshots/*.yml"],
            )
            objs += [render_configmap("ai-code", n, code), render_configmap("rag-corpus", n, corpus)]
        if "obs" in profiles:
            n = ns("obs")
            prom = fill(txt(root / "deploy/k8s/obs/prometheus.yml.tmpl"), values)
            if "governance" in profiles:
                prom += fill(txt(comp / "prometheus/trino.yml.tmpl"), values).replace(
                    "/tmp/svc-prom.secret", "/etc/prom-secrets/svc-prom.secret"
                )
            dash = {f.name: f.read_text() for f in sorted((comp / "grafana/dashboards").glob("*.json"))}
            dash.pop("containers.json")  # the cAdvisor docker-label series do not exist here: the Kubernetes variant
            dash["containers.json"] = txt(root / "deploy/k8s/obs/dashboards/containers-k8s.json")
            realm = values["KEYCLOAK_REALM"]
            objs += [
                render_configmap("lh-obs-prometheus-config", n, {"prometheus.yml": prom}),
                render_secret("svc-prom", n, {"svc-prom.secret": values["KEYCLOAK_SVC_PROM_SECRET"]}),
                render_configmap("grafana-dashboards", n, dash),
                render_secret(
                    "grafana-admin", n, {"admin-user": "admin", "admin-password": values["GRAFANA_ADMIN_PASSWORD"]}
                ),
                render_configmap(
                    "grafana-env",
                    n,
                    {
                        "GF_SERVER_ROOT_URL": f"http://localhost:{values['PORT_GRAFANA']}",
                        "GF_AUTH_GENERIC_OAUTH_ENABLED": "true" if "governance" in profiles else "false",
                        "GF_AUTH_GENERIC_OAUTH_NAME": "Keycloak",
                        "GF_AUTH_GENERIC_OAUTH_CLIENT_ID": "grafana",
                        "GF_AUTH_GENERIC_OAUTH_SCOPES": "openid profile email",
                        "GF_AUTH_GENERIC_OAUTH_AUTH_URL": f"http://localhost:{values['PORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/auth",
                        "GF_AUTH_GENERIC_OAUTH_TOKEN_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/token",
                        "GF_AUTH_GENERIC_OAUTH_API_URL": f"http://keycloak:{values['CPORT_KEYCLOAK']}/realms/{realm}"
                        "/protocol/openid-connect/userinfo",
                        "GF_AUTH_GENERIC_OAUTH_LOGIN_ATTRIBUTE_PATH": "preferred_username",
                        "GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_PATH": "contains(roles[*], 'grafana-admin') && 'GrafanaAdmin'"  # noqa: E501
                        " || contains(roles[*], 'grafana-viewer') && 'Viewer'",
                        "GF_AUTH_GENERIC_OAUTH_ROLE_ATTRIBUTE_STRICT": "true",
                        "GF_AUTH_GENERIC_OAUTH_ALLOW_ASSIGN_GRAFANA_ADMIN": "true",
                        "GF_AUTH_GENERIC_OAUTH_USE_PKCE": "true",
                    },
                ),
                render_configmap("dagster-exporter-code", n, tree_files(root, ["orchestration/*.py"], "")),
            ]
            objs[-1]["data"] = {k.removeprefix("orchestration--"): v for k, v in objs[-1]["data"].items()}
        return objs

    def up(self, profiles: Sequence[str]) -> None:
        self.start_minikube()
        self.enable_metrics()
        self.guard()
        budget_guard(profiles, self.budgets, self.mem_total())
        self.apply(
            *[
                o
                for p in profiles
                for o in (render_namespace(p), render_quota(p, self.budgets), render_limitrange(p, self.budgets))
            ]
        )
        changed = self.sync_images(profiles)
        self.apply(*self.config_objects(profiles))
        compose = self.compose_config()
        self.apply(
            *[render_alias(n, o, p) for p, names in alias_map(compose, profiles).items() for n, o in names.items()]
        )
        catalog = self.root / "deploy/compose/trino/catalog/catalog.properties.tmpl"
        values = read_env(Path(self.env_file()))
        for p in profiles:
            chart = self.root / "deploy" / "k8s" / p
            if not (chart / "charts").is_dir():
                raise Refused("chart dependencies are missing: run make k8s-deps")
            args = ["upgrade", "--install", f"lh-{p}", str(chart), "-n", ns(p), "--wait", "--timeout", "20m"]
            if p == "core":
                args += ["--set-file", f"trino.catalogs.{values['POLARIS_CATALOG']}={catalog}"]
                # subPath mounts into the chart's read-only /etc/trino fail on the node (runc "not a directory"): ship
                # every file in the chart's own ConfigMap instead (a same-named key overrides the generated one).
                t = self.root / "deploy/compose/trino"
                mode = "oauth2" if "governance" in profiles else "none"
                for key, src in (
                    ("config\\.properties", self.trino_config(t / f"config.{mode}.properties", values)),
                    ("jvm\\.config", t / "jvm.config"),
                    ("node\\.properties", t / "node.properties"),
                    ("access-control\\.properties", t / f"access-control.{mode}.properties"),
                    ("rules\\.json", t / "rules.json"),
                    ("http-event-listener\\.properties", t / "http-event-listener.properties"),
                ):
                    args += ["--set-file", f"trino.coordinator.additionalConfigFiles.{key}={src}"]
            if p == "core":
                self.pin_recreate()  # before: an upgrade would otherwise surge a second pod past the namespace quota
            self.helm(*args)
            if p == "core":
                self.pin_recreate()
            if changed:
                self.kubectl("-n", ns(p), "rollout", "restart", "deployment", "statefulset")
        self.kubectl(
            "-n",
            ns("core"),
            "wait",
            "--for=condition=complete",
            "job/polaris-bootstrap",
            "job/polaris-catalog-init",
            "--timeout=10m",
        )
        print("up: " + ", ".join(profiles))

    def deps(self) -> None:
        charts = [self.root / "deploy/k8s" / p / "Chart.yaml" for p in SUPPORTED]
        with tempfile.TemporaryDirectory() as tmp:
            repos = Path(tmp) / "repositories.yaml"
            repos.write_text(repo_config(charts))
            for p in SUPPORTED:
                rc, _, err = self.run(
                    [
                        "helm",
                        "dependency",
                        "build",
                        str(self.root / "deploy/k8s" / p),
                        "--repository-config",
                        str(repos),
                        "--repository-cache",
                        str(Path(tmp) / "cache"),
                    ],
                    None,
                    600,
                )
                if rc:  # the lock may be older than a library change; update re-resolves the file:// dependency
                    rc, _, err = self.run(
                        [
                            "helm",
                            "dependency",
                            "update",
                            str(self.root / "deploy/k8s" / p),
                            "--repository-config",
                            str(repos),
                            "--repository-cache",
                            str(Path(tmp) / "cache"),
                        ],
                        None,
                        600,
                    )
                if rc:
                    raise Refused(f"helm dependency {p}: {err.strip()[-400:]}")
        print("deps: charts fetched")

    def down(self, profiles: Sequence[str] = SUPPORTED) -> None:
        self.guard()
        for p in reversed(profiles):
            rc, _, _ = self.run(["helm", "--kube-context", CONTEXT, "status", f"lh-{p}", "-n", ns(p)], None, 60)
            if rc == 0:
                # wait for the pods too, so a following `up` finds the quota free
                self.helm("uninstall", f"lh-{p}", "-n", ns(p), "--cascade", "foreground", "--wait")
        print("down: releases removed (volumes, namespaces and secrets are kept)")

    def reset(self) -> None:
        if os.environ.get("CONFIRM") != "yes":
            raise Refused("refusing: this deletes the minikube cluster and all its data; rerun with CONFIRM=yes")
        self.minikube("delete")
        if self.state.exists():
            self.state.unlink()
        print("reset: minikube cluster deleted")

    def doctor(self) -> list[str]:
        problems = []
        for tool in ("docker", "kubectl", "helm", "minikube", "kustomize"):
            rc, _, _ = self.run(["which", tool], None, 10)
            if rc:
                problems.append(f"{tool} is not installed")
        rc, out, _ = self.run(["docker", "ps", "--format", "{{.Names}}"], None, 30)
        if rc == 0 and any(n.startswith(COMPOSE_PREFIX) for n in out.split()):
            problems.append("Compose stack containers are running; run make down first (ports and RAM)")
        rc, out, _ = self.run(["docker", "run", "--rm", "alpine:3", "df", "-k", "/"], None, 120)
        if rc == 0:
            try:
                free_kb = int(out.strip().splitlines()[-1].split()[3])
                need = self.budgets["k8s"]["min_free_disk_gb"]
                if free_kb / 1e6 < need:
                    problems.append(f"Docker VM has {free_kb / 1e6:.0f} GB free, need {need} GB")
            except (ValueError, IndexError):
                pass
        return problems


# ---- port forwards and smoke ----


def forward_plan(ports: dict, running: Sequence[str]) -> list[tuple[str, str, int, int]]:
    """(namespace, Service, host port, container port) for each forward of a running profile (ports.toml)."""
    host = {n: p for t in ports["profiles"].values() for n, p in t.items()}
    out = []
    for name, (prof, svc) in FORWARDS.items():
        key = CONTAINER_KEY.get(name, name)
        if prof in running and name in host and key in ports["container"]:
            out.append((ns(prof), svc, host[name], ports["container"][key]))
    return out


def forward(c: Cluster, profiles: Sequence[str]) -> int:
    c.guard()
    ports = tomllib.loads((c.root / "deploy" / "ports.toml").read_text())
    procs = []
    try:
        for n, svc, hp, cp in forward_plan(ports, profiles):
            procs.append(
                subprocess.Popen(
                    [
                        "kubectl",
                        "--context",
                        CONTEXT,
                        "-n",
                        n,
                        "port-forward",
                        "--address",
                        "127.0.0.1",
                        f"svc/{svc}",
                        f"{hp}:{cp}",
                    ],
                    stdout=subprocess.DEVNULL,
                )
            )
            print(f"http://127.0.0.1:{hp} -> {n}/{svc}:{cp}")
        for p in procs:
            p.wait()
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
    return 0


class Smoke:
    def __init__(self, c: Cluster, profiles: Sequence[str]):
        self.c, self.profiles = c, profiles
        self.env = read_env(Path(c.env_file()))

    def ok(self, msg: str) -> None:
        print(f"ok: {msg}")

    def fail(self, msg: str) -> None:
        raise Refused(f"FAIL: {msg}")

    def sh(self, profile: str, target: str, script: str, *, stdin: str | None = None, python: bool = False) -> str:
        cmd = ["python", "-"] if python else ["sh", "-c", script]
        args = ["-n", ns(profile), "exec", "-i", target, "--", *cmd]
        try:
            return self.c.kubectl(*args, stdin=script if python else stdin, timeout=600)
        except Refused as e:
            self.fail(str(e))
            return ""

    def svc_token(self) -> str:
        """Keycloak client-credentials token of svc-e2e, fetched from inside the cluster (Trino needs a login with governance)."""  # noqa: E501
        code = (
            "import json, os, urllib.parse as p, urllib.request as u\n"
            "b = p.urlencode({'grant_type': 'client_credentials', 'client_id': 'svc-e2e',"
            " 'client_secret': os.environ['KEYCLOAK_SVC_E2E_SECRET']}).encode()\n"
            f"r = u.urlopen('http://keycloak:8080/realms/{self.env['KEYCLOAK_REALM']}/protocol/openid-connect/token', b, timeout=20)\n"  # noqa: E501
            "print(json.load(r)['access_token'])\n"
        )  # noqa: E501
        return self.py("governance", "deploy/audit-writer", code).strip()

    def trino(self, sql: str) -> str:
        if "governance" not in self.profiles:
            return self.c.kubectl(
                "-n", ns("core"), "exec", "deploy/trino-coordinator", "--", "trino", "--execute", sql
            ).strip()
        script = (
            'trino --server "https://trino:${TRINO_HTTPS_PORT}" --truststore-path /etc/trino/tls/trino.pem'
            ' --access-token "$TRINO_TOKEN" --user service-account-svc-e2e --execute "$1"'
        )
        return self.c.kubectl(
            "-n", ns("core"), "exec", "deploy/trino-coordinator", "--",
            "env", f"TRINO_TOKEN={self.svc_token()}", "sh", "-c", script, "sh", sql,
        ).strip()  # fmt: skip

    def core(self) -> None:
        self.c.kubectl("-n", ns("core"), "wait", "--for=condition=available", "deployment", "--all", "--timeout=300s")
        self.c.kubectl(
            "-n",
            ns("core"),
            "wait",
            "--for=jsonpath={.status.readyReplicas}=1",
            "statefulset/postgres",
            "--timeout=300s",
        )
        self.ok("deployments and postgres ready")
        self.c.kubectl(
            "-n",
            ns("core"),
            "wait",
            "--for=condition=complete",
            "job/polaris-bootstrap",
            "job/polaris-catalog-init",
            "--timeout=300s",
        )
        self.ok("polaris-bootstrap and polaris-catalog-init completed")
        cat = self.env["POLARIS_CATALOG"]
        sch = f"smoke_{os.getpid()}"
        self.trino(f"CREATE SCHEMA {cat}.{sch}")
        self.trino(f"CREATE TABLE {cat}.{sch}.t AS SELECT * FROM (VALUES (1, 2.5e0), (2, 3.5e0)) v(id, x)")
        res = self.trino(f"SELECT count(*), sum(x) FROM {cat}.{sch}.t")
        if res != '"2","6.0"':
            self.fail(f"SELECT returned {res}")
        self.ok(f"Trino CREATE SCHEMA, CTAS and SELECT through Polaris and SeaweedFS: {res}")
        self.trino(f"DROP TABLE {cat}.{sch}.t")
        self.trino(f"DROP SCHEMA {cat}.{sch}")
        shown = self.trino(f"SHOW SCHEMAS FROM {cat}")
        for s in ("bronze", "silver", "gold"):
            if f'"{s}"' not in shown.splitlines():
                self.fail(f"namespace {s} missing")
        self.ok("namespaces bronze, silver, gold; table dropped with purge")

    def etl(self) -> None:
        self.c.kubectl("-n", ns("etl"), "wait", "--for=condition=available", "deployment", "--all", "--timeout=600s")
        self.c.kubectl(
            "-n",
            ns("etl"),
            "wait",
            "--for=jsonpath={.status.readyReplicas}=1",
            "statefulset/redpanda",
            "--timeout=300s",
        )
        self.ok("etl deployments and redpanda ready")
        self.sh("etl", "deploy/spark", "curl -sf http://localhost:4040/api/v1/applications >/dev/null")
        self.ok("Spark UI answers")
        graphql = (
            "import json, urllib.request as u\n"
            "q = {'query': '{ workspaceOrError { ... on Workspace { locationEntries { name '\n"
            "'locationOrLoadError { __typename } } } } }'}\n"
            "h = {'Content-Type': 'application/json'}\n"
            "r = u.urlopen(u.Request('http://dagster-webserver:3000/graphql', json.dumps(q).encode(), h), timeout=20)\n"
            "body = r.read().decode()\nassert 'RepositoryLocation' in body, body\nprint('loaded')\n"
        )
        self.sh("etl", "deploy/dagster-daemon", graphql, python=True)
        self.ok("Dagster loaded the code location")
        self.sh("etl", "deploy/dagster-daemon", "dbt --version >/dev/null")
        self.ok("dbt runs in the code-location pod")
        self.sh(
            "etl",
            "deploy/dagster-daemon",
            (self.c.root / "deploy/compose/dagster/smoke_etl.py").read_text(),
            python=True,
        )
        self.ok("data path (smoke_etl.py)")
        shop = (
            "import json, os, time, urllib.error, urllib.request\nbase = os.environ['SHOP_API_URL']\n"
            "def total(e):\n"
            "    for _ in range(3):  # the shop API answers 429 on every Nth request\n"
            "        try:\n"
            "            return json.load(urllib.request.urlopen(f'{base}/{e}?page_size=1', timeout=10))['total']\n"
            "        except urllib.error.HTTPError as err:\n"
            "            if err.code != 429:\n"
            "                raise\n"
            "            time.sleep(int(err.headers.get('Retry-After', '1')))\n"
            "    raise SystemExit(f'{e}: still 429')\n"
            "for e, want in (('customers', 2020), ('products', 505)):\n"
            "    t = total(e)\n"
            "    assert t == want, (e, t)\n"
        )
        self.sh("etl", "deploy/dagster-daemon", shop, python=True)
        self.ok("shop API serves customers and products")
        topic = f"smoke_{os.getpid()}"
        rpk2 = 'rpk -X brokers="$KAFKA_BROKERS" '
        got = self.sh(
            "etl",
            "sts/redpanda",
            f"{rpk2}topic create {topic} -p 3 >/dev/null && "
            f'printf "ping\\n" | {rpk2}topic produce {topic} >/dev/null && '
            f"{rpk2}topic consume {topic} -n 1 -o start -f '%v'; {rpk2}topic delete {topic} >/dev/null",
        ).strip()
        if got != "ping":
            self.fail(f"Redpanda returned {got!r}")
        self.ok("Redpanda produce and consume on the advertised broker address")
        jup = (
            "import os, urllib.error, urllib.request as u\n"
            "def code(path, tok=None):\n    h = {'Authorization': 'token ' + tok} if tok else {}\n"
            "    try:\n        req = u.Request('http://localhost:8888/' + path, headers=h)\n"
            "        return u.urlopen(req, timeout=10).status\n"
            "    except urllib.error.HTTPError as e:\n        return e.code\n"
            "assert code('api/contents') == 403\nassert code('api/contents', 'wrong') == 403\n"
            "assert code('api/contents', os.environ['JUPYTER_TOKEN']) == 200\n"
        )
        self.sh("etl", "deploy/jupyterlab", jup, python=True)
        self.ok("JupyterLab refuses requests without the token and serves them with it")
        clients = (
            "import json, os, duckdb, trino, urllib.parse, urllib.request\nfrom pyspark.sql import SparkSession\nenv = os.environ\n"  # noqa: E501
            "duckdb.connect().execute('LOAD httpfs; LOAD iceberg; LOAD avro')\n"
            "if env.get('TRINO_AUTH', 'none') == 'oauth2':\n"
            "    form = {'grant_type': 'client_credentials', 'client_id': 'svc-notebooks',"
            " 'client_secret': env['KEYCLOAK_SVC_NOTEBOOKS_SECRET']}\n"
            "    r = urllib.request.urlopen(urllib.request.Request(env['KEYCLOAK_TOKEN_URL'],"
            " data=urllib.parse.urlencode(form).encode()), timeout=20)\n"
            "    conn = trino.dbapi.connect(host=env['TRINO_HOST'], port=int(env['TRINO_TLS_PORT']),"
            " user='service-account-svc-notebooks', http_scheme='https',"
            " auth=trino.auth.JWTAuthentication(json.load(r)['access_token']), verify=env['TRINO_CA'])\n"
            "else:\n"
            "    conn = trino.dbapi.connect(host=env['TRINO_HOST'], port=int(env['TRINO_PORT']), user='smoke')\n"
            "c = conn.cursor()\n"
            "c.execute('SELECT 1'); assert c.fetchone()[0] == 1\n"
            "assert SparkSession.builder.getOrCreate().sql('SELECT 1').first()[0] == 1\n"
        )  # noqa: E501
        self.sh("etl", "deploy/jupyterlab", clients, python=True)
        self.ok("DuckDB extensions, Trino and Spark Connect work in JupyterLab")

    def py(self, profile: str, target: str, code: str) -> str:
        return self.sh(profile, target, code, python=True)

    def ready(self, profile: str, *statefulsets: str) -> None:
        self.c.kubectl("-n", ns(profile), "wait", "--for=condition=available", "deployment", "--all", "--timeout=600s")
        for sts in statefulsets:
            self.c.kubectl(
                "-n",
                ns(profile),
                "wait",
                "--for=jsonpath={.status.readyReplicas}=1",
                f"statefulset/{sts}",
                "--timeout=600s",  # noqa: E501
            )

    def governance(self) -> None:
        self.ready("governance", "opensearch", "keycloak")
        self.c.kubectl("-n", ns("governance"), "wait", "--for=condition=complete", "job/governance-db", "--timeout=60s")
        self.ok("governance deployments and opensearch ready, governance-db completed")
        realm = self.env["KEYCLOAK_REALM"]
        code = (
            "import json, os, ssl, urllib.error, urllib.request as u\n"
            "g = lambda url, **k: u.urlopen(url, timeout=20, **k).read().decode()\n"
            f"d = json.loads(g('http://keycloak:8080/realms/{realm}/.well-known/openid-configuration'))\n"
            "assert d['token_endpoint'].endswith('/protocol/openid-connect/token'), d\n"
            "assert json.loads(g('http://openmetadata:8585/api/v1/system/version'))['version']\n"
            "assert json.loads(g('http://opensearch:9200/_cluster/health'))['status'] in ('green', 'yellow')\n"
            "for p in ('dagster', 'jupyter'):\n    assert g(f'http://oauth2-proxy-{p}:4180/ping') == 'OK'\n"
            "ctx = ssl.create_default_context(cafile='/etc/trino-tls/trino.pem')\n"
            "req = u.Request('https://trino:8443/v1/statement', data=b'SELECT 1', headers={'X-Trino-User': 'x'})\n"
            "try:\n    u.urlopen(req, timeout=20, context=ctx)\n    raise SystemExit('Trino HTTPS answered without a token')\n"  # noqa: E501
            "except urllib.error.HTTPError as e:\n    assert e.code == 401, e.code\n"
        )
        self.py("governance", "deploy/audit-writer", code)
        self.ok(
            "Keycloak realm, OpenMetadata, OpenSearch, both oauth2-proxy; Trino HTTPS verifies the CA and refuses without a token"  # noqa: E501
        )  # noqa: E501

    def bi(self) -> None:
        self.ready("bi")
        self.c.kubectl(
            "-n", ns("bi"), "wait", "--for=condition=complete", "job/bi-db", "job/superset-init", "--timeout=60s"
        )  # noqa: E501
        self.ok("bi deployments ready, bi-db and superset-init (assets imported) completed")
        code = (
            "import urllib.request as u\n"
            "for url in ('http://cube:4000/readyz', 'http://localhost:8088/health'):\n"
            "    assert u.urlopen(url, timeout=20).status == 200, url\n"
        )
        self.py("bi", "deploy/superset", code)
        self.ok("Cube /readyz and Superset /health answer")

    def ai(self) -> None:
        self.ready("ai")
        self.c.kubectl(
            "-n", ns("ai"), "wait", "--for=condition=complete", "job/ai-db", "job/rag-index", "--timeout=60s"
        )  # noqa: E501
        self.py(
            "ai",
            "deploy/chat",
            "import urllib.request as u\nassert u.urlopen('http://localhost:8501/_stcore/health', timeout=10).status == 200\n",  # noqa: E501
        )  # noqa: E501
        self.ok("chat healthy, ai-db and rag-index completed")

    def obs(self) -> None:
        self.ready("obs")
        self.c.kubectl("-n", ns("obs"), "wait", "--for=condition=complete", "job/obs-db", "--timeout=60s")
        want = ["prometheus", "kubelet-cadvisor", "postgres", "dagster-exporter", "polaris", "seaweedfs"]
        if "governance" in self.profiles:
            want.append("trino")
        code = (
            "import base64, json, os, time, urllib.request as u\n"
            f"want = {want!r}\n"
            "def up():\n    d = json.load(u.urlopen('http://prometheus:9090/api/v1/targets', timeout=20))['data']['activeTargets']\n"  # noqa: E501
            "    return {t['labels']['job']: t['health'] for t in d}\n"
            "end = time.time() + 180\n"
            "while True:\n    got = up()\n    bad = [j for j in want if got.get(j) != 'up']\n"
            "    if not bad or time.time() > end:\n        break\n    time.sleep(10)\n"
            "assert not bad, (bad, got)\n"
            "tok = base64.b64encode(('admin:' + os.environ['GRAFANA_ADMIN_PASSWORD']).encode()).decode()\n"
            "r = u.Request('http://grafana:3000/api/search?type=dash-db', headers={'Authorization': 'Basic ' + tok})\n"
            "titles = [x['title'] for x in json.load(u.urlopen(r, timeout=20))]\n"
            "assert len(titles) == 4, titles\n"
            'q = \'sum(container_memory_working_set_bytes{namespace="lakehouse-obs",container!=""})\'\n'
            "res = json.load(u.urlopen('http://prometheus:9090/api/v1/query?query=' + u.quote(q), timeout=20))['data']['result']\n"  # noqa: E501
            "assert res and float(res[0]['value'][1]) > 0, res\n"
        )
        self.py("obs", "deploy/dagster-exporter", code)
        self.ok(f"Prometheus targets up ({', '.join(want)}), 4 Grafana dashboards, per-pod series from the kubelet")

    def run_all(self) -> None:
        self.c.guard()
        self.core()
        if "etl" in self.profiles:
            self.etl()
        for name in ("governance", "bi", "ai", "obs"):
            if name in self.profiles:
                getattr(self, name)()
        print("k8s smoke passed: " + ", ".join(self.profiles))


def main(argv: list[str] | None = None, cluster: Cluster | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("up", "smoke", "forward"):
        sub.add_parser(name).add_argument("--profiles", default="core")
    for name in ("doctor", "deps", "down", "reset"):
        sub.add_parser(name)
    a = ap.parse_args(argv)
    c = cluster or Cluster()
    try:
        if a.cmd == "doctor":
            problems = c.doctor()
            for p in problems:
                print(f"FAIL: {p}")
            if not problems:
                print("k8s doctor: ok")
            return 1 if problems else 0
        if a.cmd == "deps":
            c.deps()
        elif a.cmd == "up":
            c.up(normalize_profiles(a.profiles))
        elif a.cmd == "smoke":
            Smoke(c, normalize_profiles(a.profiles)).run_all()
        elif a.cmd == "forward":
            return forward(c, normalize_profiles(a.profiles))
        elif a.cmd == "down":
            c.down()
        elif a.cmd == "reset":
            c.reset()
    except Refused as e:
        print(f"k8s: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
