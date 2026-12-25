"""Pure functions that render Kubernetes objects, the env split and file helpers (unit tested)."""

from __future__ import annotations

import base64
import json
import math
import re
import tarfile
from collections.abc import Sequence
from pathlib import Path

from .common import CERT_MANAGER, GIB, JOBS, RENAMED, SERVICES, Refused, normalize_profiles, ns

SECRET_KEY_RE = re.compile(r"(SECRET|PASSWORD|TOKEN|_KEY)(_|$)")
DB_SCRIPTS = {  # profile -> script whose heredoc SQL bootstraps the roles and databases (single source)
    "governance": "governance_db.sh",
    "bi": "bi_obs_db.sh",
    "obs": "bi_obs_db.sh",
    "ai": "ai_db.sh",
}
HOST_OLLAMA = "host.minikube.internal"  # the host from a minikube pod
# Pod Security Admission (#316 F13): violations of `restricted` are reported, those of `baseline` refused
POD_SECURITY_LABELS = {
    f"pod-security.kubernetes.io/{mode}": level
    for mode, level in (("enforce", "baseline"), ("warn", "restricted"), ("audit", "restricted"))
}


def strip_chart_tests(archive: Path) -> None:
    """Rewrite a fetched chart archive without its `helm test` hooks: two of them run an unpinned `busybox` that no
    value can change (#316 F8), and nothing here runs `helm test`."""
    with tarfile.open(archive) as src:
        members = src.getmembers()
        keep = [m for m in members if "/templates/tests/" not in m.name]
        if len(keep) == len(members):
            return
        out = archive.with_suffix(".tmp")
        with tarfile.open(out, "w:gz") as dst:
            for m in keep:
                dst.addfile(m, src.extractfile(m) if m.isfile() else None)
    out.replace(archive)


def quantity_mi(gib: float) -> str:
    return f"{math.ceil(gib * 1024)}Mi"


def render_namespace(profile: str) -> dict:
    return {
        "apiVersion": "v1",
        "kind": "Namespace",
        "metadata": {
            "name": ns(profile),
            "labels": {"lakehouse/profile": profile, "app.kubernetes.io/part-of": "lab", **POD_SECURITY_LABELS},
        },
    }


def render_default_serviceaccount(profile: str) -> dict:
    """Pods that name no account use `default`, the upstream charts' too: none of them calls the API (#316 F12)."""
    return {
        "apiVersion": "v1",
        "kind": "ServiceAccount",
        "metadata": {"name": "default", "namespace": ns(profile)},
        "automountServiceAccountToken": False,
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


def budget_need(profiles: Sequence[str], budgets: dict) -> float:
    k = budgets["k8s"]
    return sum(k["requests"][p] for p in profiles) + k["control_plane_gib"]


def budget_guard(profiles: Sequence[str], budgets: dict, mem_total_bytes: int) -> None:
    """sum(requests) + control plane <= MemTotal - margin (ADR-0010 s7); minikube reports the VM as allocatable."""
    k = budgets["k8s"]
    need = budget_need(profiles, budgets)
    have = mem_total_bytes / GIB - k["margin_gib"]
    if need > have:
        raise Refused(
            f"memory requests {need:.2f} GiB (incl. control plane) exceed {have:.2f} GiB "
            f"(MemTotal {mem_total_bytes / GIB:.2f} GiB - margin {k['margin_gib']} GiB); start fewer profiles"
        )


def budget_static(budgets: dict) -> list[tuple[str, bool, str]]:
    """The guard of `make up` on every `[[combination]]`, with the Docker VM's MemTotal from `[k8s] mem_total_gib`."""
    k = budgets["k8s"]
    have = k["mem_total_gib"] - k["margin_gib"]
    rows = []
    for combo in budgets.get("combination", []):
        profiles = normalize_profiles(",".join(combo["profiles"]))
        need = budget_need(profiles, budgets)
        quota = sum(budgets["profiles"][p] for p in profiles)
        detail = f"{'+'.join(profiles)}: requests {need:.2f} of {have:.2f} GiB, quota {quota:g} GiB"
        rows.append((combo["name"], need <= have, detail))
    return rows


def is_secret_key(name: str) -> bool:
    return bool(SECRET_KEY_RE.search(name)) and not name.startswith(("PORT_", "CPORT_")) and not name.endswith("_URL")


def derived_env(values: dict[str, str]) -> dict[str, str]:
    """Values derived from .env, as plain ConfigMap keys."""
    realm = values.get("KEYCLOAK_REALM", "")
    cp = lambda n: values[f"CPORT_{n}"]  # noqa: E731
    out = {
        "DAGSTER_GRPC_PORT": cp("DAGSTER_GRPC"),
        "SPARK_UI_PORT": cp("SPARK_UI"),
        "SPARK_CONNECT_PORT": cp("SPARK_CONNECT"),
        "TRINO_HTTP_PORT": cp("TRINO"),
        "TRINO_HTTPS_PORT": cp("TRINO_HTTPS"),
        "TRINO_TLS_PORT": cp("TRINO_HTTPS"),
        "TRINO_CA": "/etc/trino-tls/ca.pem",
        "KEYCLOAK_TOKEN_URL": f"http://keycloak:{values.get('CPORT_KEYCLOAK', '8080')}/realms/{realm}"
        "/protocol/openid-connect/token",
    }
    if values.get("OLLAMA_URL"):
        out["OLLAMA_URL"] = values["OLLAMA_URL"].replace("host.docker.internal", HOST_OLLAMA)
    return {k: v for k, v in out.items() if v is not None}


def split_env(values: dict[str, str]) -> tuple[dict[str, str], dict[str, str]]:
    merged = {**values, **derived_env(values)}
    plain = {k: v for k, v in merged.items() if not is_secret_key(k)}
    secret = {k: v for k, v in merged.items() if is_secret_key(k)}
    return plain, secret


def alias_map(profiles: Sequence[str]) -> dict[str, dict[str, str]]:
    """namespace profile -> {service name: owning profile} for each long-running service of another profile.
    Rendered as ExternalName Services, so each URL in .env resolves in every namespace (ADR-0010 s4)."""
    owner = dict(RENAMED)
    owner.update({n: p for n, p in SERVICES.items() if p in profiles and n not in JOBS})
    return {p: {n: o for n, o in sorted(owner.items()) if o != p} for p in profiles if p != CERT_MANAGER}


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


def render_secret(name: str, namespace: str, data: dict[str, str | bytes]) -> dict:
    enc = {k: base64.b64encode(v if isinstance(v, bytes) else v.encode()).decode() for k, v in data.items()}
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "namespace": namespace},
        "type": "Opaque",
        "data": enc,
    }


def s3_identities(values: dict[str, str]) -> str:
    """SeaweedFS identities (ADR-0014): `polaris` is the admin Polaris signs as; `lab` is the key of the clients,
    limited to the buckets that hold no table. Tables are reached with the credentials Polaris vends."""
    buckets = (values["S3_BUCKET_LANDING"], values["S3_BUCKET_CHECKPOINTS"])
    idents = (
        ("polaris", "S3_ADMIN_", ["Admin", "Read", "Write", "List", "Tagging"]),
        ("lab", "S3_", [f"{a}:{b}" for b in buckets for a in ("Read", "Write", "List", "Tagging")]),
    )
    return json.dumps(
        {
            "identities": [
                {
                    "name": name,
                    "credentials": [
                        {"accessKey": values[f"{prefix}ACCESS_KEY"], "secretKey": values[f"{prefix}SECRET_KEY"]}
                    ],
                    "actions": actions,
                }
                for name, prefix, actions in idents
            ]
        }
    )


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
