"""Parallel image pulls on a new cluster (#285): a kubelet drop-in configuration.

The kubelet pulls one image at a time by default, and `maxParallelImagePulls` has no command line flag, so the settings
go in a drop-in file under `~/.minikube/files`, which minikube copies into the node before the kubelet starts.
"""

from __future__ import annotations

import json
from pathlib import Path

from .encryption import minikube_home

MAX_PARALLEL_PULLS = 4  # bounded: every pull also unpacks layers on the node's CPUs and disk
NODE_DIR = "/var/lib/minikube/kubelet.conf.d"  # on the node's volume, so it survives `minikube stop`
FILE_NAME = "10-parallel-pulls.conf"  # the kubelet reads only *.conf
EXTRA_CONFIG = f"--extra-config=kubelet.config-dir={NODE_DIR}"


def config_path() -> Path:
    return minikube_home() / "files" / NODE_DIR.lstrip("/") / FILE_NAME


def write_config() -> None:
    path = config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    config = {
        "apiVersion": "kubelet.config.k8s.io/v1beta1",
        "kind": "KubeletConfiguration",
        "serializeImagePulls": False,
        "maxParallelImagePulls": MAX_PARALLEL_PULLS,
    }
    path.write_text(json.dumps(config))  # JSON is valid YAML
