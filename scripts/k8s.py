#!/usr/bin/env python3
"""Kubernetes (minikube) driver behind `make up`, `smoke`, `down` and friends (ADR-0010).

Stdlib only; run as `python3 -I scripts/k8s.py`.

Every kubectl, helm and minikube call is pinned to the context `minikube`; any other context, or a node not named
`minikube`, is refused before anything is changed (`require_minikube`). Secrets are native Secrets rendered here from
`.env`; they never enter Git, Helm values or release history.

Subcommands: normalize --profiles, doctor, budget (static, every combination of budgets.toml), deps, up --profiles,
forward, smoke --profiles, down, reset (needs CONFIRM=yes in the environment).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves the script's directory off sys.path

from kube.cluster import Cluster  # noqa: E402
from kube.common import (  # noqa: E402, F401
    CONTEXT,
    GIB,
    JOBS,
    KUBERNETES_VERSION,
    MIB,
    NODE,
    NS_PREFIX,
    RENAMED,
    ROOT,
    SERVICES,
    SUPPORTED,
    Refused,
    Runner,
    normalize_profiles,
    ns,
    require_minikube,
    run,
)
from kube.forward import CONTAINER_KEY, FORWARDS, forward, forward_plan, forwarding  # noqa: E402, F401
from kube.images import IMAGES  # noqa: E402, F401
from kube.render import (  # noqa: E402, F401
    DB_SCRIPTS,
    HOST_OLLAMA,
    SECRET_KEY_RE,
    alias_map,
    budget_guard,
    budget_static,
    db_bootstrap,
    derived_env,
    fill,
    is_secret_key,
    quantity_mi,
    read_env,
    render_alias,
    render_configmap,
    render_limitrange,
    render_namespace,
    render_quota,
    render_secret,
    repo_config,
    s3_identities,
    split_env,
    tree_files,
)
from kube.smoke import Smoke  # noqa: E402


def main(argv: list[str] | None = None, cluster: Cluster | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("up", "smoke", "forward"):
        sub.add_parser(name).add_argument("--profiles", default="core")
    sub.add_parser("normalize").add_argument("--profiles", default="core")
    sub.choices["up"].add_argument("--keep-governance", action="store_true", help="add governance if it is installed")
    for name in ("doctor", "budget", "deps", "down", "reset", "metadata-ingest"):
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
        if a.cmd == "normalize":
            print(",".join(normalize_profiles(a.profiles)))
            return 0
        if a.cmd == "budget":
            rows = budget_static(c.budgets)
            for name, ok, detail in rows:
                print(f"[{'ok' if ok else 'FAIL'}] {name}: {detail}")
            return 0 if rows and all(ok for _, ok, _ in rows) else 1
        if a.cmd == "deps":
            c.deps()
        elif a.cmd == "up":
            c.up(normalize_profiles(a.profiles), keep_governance=a.keep_governance)
        elif a.cmd == "smoke":
            Smoke(c, normalize_profiles(a.profiles)).run_all()
        elif a.cmd == "forward":
            return forward(c, normalize_profiles(a.profiles))
        elif a.cmd == "metadata-ingest":
            c.metadata_ingest()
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
