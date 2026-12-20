"""Encryption of Secrets at rest in etcd (#281): the apiserver reads an EncryptionConfiguration that holds the key.

The file is written under `~/.minikube/files`, which minikube copies into the node before the apiserver starts. It is
the only host copy of the key: never printed, never in `.env` or Git, removed by `reset`.
"""

from __future__ import annotations

import base64
import json
import os
from pathlib import Path

FILE_NAME = "lakehouse-encryption.yaml"
NODE_PATH = f"/var/lib/minikube/certs/{FILE_NAME}"  # the apiserver pod already mounts this directory
FLAG = "encryption-provider-config"
EXTRA_CONFIG = f"--extra-config=apiserver.{FLAG}={NODE_PATH}"
PREFIX = b"k8s:enc:aescbc:v1:"  # how a value that this configuration encrypted starts in etcd


def minikube_home() -> Path:
    """Where minikube keeps its state: MINIKUBE_HOME may name the `.minikube` directory or its parent."""
    home = Path(os.environ.get("MINIKUBE_HOME") or Path.home())
    return home if home.name == ".minikube" else home / ".minikube"


def key_path() -> Path:
    return minikube_home() / "files" / NODE_PATH.lstrip("/")


def write_key() -> None:
    """Create the key file (0600) unless it exists: a replaced key leaves Secrets unreadable."""
    path = key_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = {"name": "key1", "secret": base64.b64encode(os.urandom(32)).decode()}
    config = {
        "apiVersion": "apiserver.config.k8s.io/v1",
        "kind": "EncryptionConfiguration",
        "resources": [{"resources": ["secrets"], "providers": [{"aescbc": {"keys": [key]}}, {"identity": {}}]}],
    }
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    with os.fdopen(fd, "w") as f:
        json.dump(config, f)  # JSON is valid YAML
