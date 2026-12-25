"""Images built on the host and loaded into the minikube node (mixin of Cluster)."""

from __future__ import annotations

from collections.abc import Sequence

from .common import CONTEXT, Refused

IMAGES = {  # tag -> (build context, dockerfile), relative to the repo root; the profile that needs it
    "lakehouse/postgres:17.12-pgvector0.8.7": ("deploy/images/postgres", "deploy/images/postgres/Dockerfile", "core"),
    "lakehouse/polaris-console:1.4.0": (
        "deploy/images/polaris-console",
        "deploy/images/polaris-console/Dockerfile",
        "core",
    ),
    "lakehouse/spark:4.1.4-iceberg1.12.0": ("deploy/images/spark", "deploy/images/spark/Dockerfile", "etl"),
    "lakehouse/dagster:1.13.33": (".", "deploy/images/dagster/Dockerfile", "etl"),
    "lakehouse/jupyterlab:4.6.7": ("deploy/images/jupyter", "deploy/images/jupyter/Dockerfile", "etl"),
    "lakehouse/openmetadata-ingestion:2.1.1.0": (
        "deploy/images/openmetadata-ingestion",
        "deploy/images/openmetadata-ingestion/Dockerfile",
        "governance",
    ),
    "lakehouse/superset:6.1.0": ("deploy/images/superset", "deploy/images/superset/Dockerfile", "bi"),
    "lakehouse/ai:1": ("deploy/images/ai", "deploy/images/ai/Dockerfile", "ai"),
    "lakehouse/dagster-exporter:0.1.0": (
        "deploy/images/dagster-exporter",
        "deploy/images/dagster-exporter/Dockerfile",
        "obs",
    ),
}


class Images:
    def sync_images(self, profiles: Sequence[str], record: dict) -> dict[str, str]:
        """Build with the host Docker (BuildKit reads Dockerfile.dockerignore), load into the node what `record` (see
        Rollout) does not have there; returns tag -> ID."""
        built = {}
        for tag, (ctx, dockerfile, prof) in IMAGES.items():
            if prof not in profiles:
                continue
            rc, _, err = self.run(
                ["docker", "build", "-t", tag, "-f", str(self.root / dockerfile), str(self.root / ctx)], None, 3600
            )
            if rc:
                raise Refused(f"docker build {tag}: {err.strip()[-400:]}")
            _, image_id, _ = self.run(["docker", "image", "inspect", "--format", "{{.Id}}", tag], None, 30)
            built[tag] = image_id = image_id.strip()
            if record["loaded"].get(tag) != image_id or not self.in_node(tag):
                # forgotten before the load: every pod on this tag is now to be replaced, also if the load fails
                for started in (record["loaded"], *record["images"].values()):
                    started.pop(tag, None)
                self.save_rollout(record)
                self.minikube("image", "load", tag)
                record["loaded"][tag] = image_id
                self.save_rollout(record)
        return built

    def in_node(self, tag: str) -> bool:
        rc, out, _ = self.run(["minikube", "-p", CONTEXT, "image", "ls"], None, 60)
        return rc == 0 and any(
            line.strip().endswith(tag.split("@")[0]) or line.strip() == tag for line in out.splitlines()
        )
