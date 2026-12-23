"""What the running pods were started with, recorded in the cluster (mixin of Cluster). Every checkout deploys to the
same cluster, so a record kept in one checkout would miss what another one did."""

from __future__ import annotations

import json

from .common import ns
from .render import render_configmap

RECORD = "lakehouse-rollout"  # a ConfigMap in the core namespace, which every `up` creates


class Rollout:
    def read_rollout(self) -> dict:
        """`env` and `images`: namespace -> what its pods were started with. `loaded`: image tag -> ID in the node."""
        out = self.kubectl(
            "-n", ns("core"), "get", "configmap", RECORD, "--ignore-not-found", "-o", "jsonpath={.data.record}"
        )
        record = json.loads(out) if out.strip() else {}
        return {key: record.get(key, {}) for key in ("env", "images", "loaded")}

    def save_rollout(self, record: dict) -> None:
        self.apply(render_configmap(RECORD, ns("core"), {"record": json.dumps(record, sort_keys=True)}))
