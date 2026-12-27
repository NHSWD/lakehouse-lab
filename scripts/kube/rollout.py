"""What the running pods were started with, recorded in the cluster (mixin of Cluster). Every checkout deploys to the
same cluster, so a record kept in one checkout would miss what another one did."""

from __future__ import annotations

import base64
import json

from .common import ns
from .render import render_secret

# A Secret, not a ConfigMap: it holds hashes of Secret values, which would let a reader test password guesses.
# It is in the core namespace, which every `up` creates.
RECORD = "lakehouse-rollout"


class Rollout:
    def read_rollout(self) -> dict:
        """`env` and `images`: namespace -> what its pods were started with. `loaded`: image tag -> ID in the node."""
        out = self.kubectl(
            "-n", ns("core"), "get", "secret", RECORD, "--ignore-not-found", "-o", "jsonpath={.data.record}"
        )
        record = json.loads(base64.b64decode(out)) if out.strip() else {}
        return {key: record.get(key, {}) for key in ("env", "images", "loaded")} | {
            key: record[key] for key in ("ports",) if key in record
        }

    def save_rollout(self, record: dict) -> None:
        self.apply(render_secret(RECORD, ns("core"), {"record": json.dumps(record, sort_keys=True)}))
