"""The on-demand OpenMetadata ingestion Job (mixin of Cluster): `make metadata-ingest`."""

from __future__ import annotations

import json
import re
import time

from .common import Refused, ns
from .render import render_configmap

INGEST_JOB = "openmetadata-ingestion"
MANIFEST = "/opt/dagster/code/transform/target/manifest.json"  # written by `dbt parse` when the code location starts


class Metadata:
    def ingest_job(self) -> str:
        """The Job as YAML. The chart holds it disabled, so `make up` never starts it (scale 0 under Compose)."""
        chart = self.root / "deploy" / "k8s" / "governance"
        if not (chart / "charts").is_dir():
            raise Refused("chart dependencies are missing: run make deps")
        rendered = self.helm(
            "template",
            "lh-governance",
            str(chart),
            "-n",
            ns("governance"),
            "--set",
            f"workloads.{INGEST_JOB}.enabled=true",
            "--show-only",
            "templates/workloads.yaml",
        )
        for doc in re.split(r"(?m)^---$", rendered):
            if re.search(r"(?m)^kind: Job$", doc) and re.search(rf"(?m)^  name: {INGEST_JOB}$", doc):
                return doc
        raise Refused(f"the governance chart renders no Job {INGEST_JOB}")

    def metadata_ingest(self, attempts: int = 360, pause: float = 5) -> None:
        """Run governance/ingest.py as a Job: it ingests the tables, dbt and the pipelines, then adds the lineage."""
        self.guard()
        namespace = ns("governance")
        if not self.governance_installed():
            raise Refused("the governance profile is not installed: run make up PROFILES=etl,governance")
        job = self.ingest_job()
        # gzip + base64: the manifest is larger than a ConfigMap may be in plain text once the project grows
        manifest = self.kubectl(
            "-n",
            ns("etl"),
            "exec",
            "deploy/dagster-daemon",
            "-c",
            "dagster-daemon",
            "--",
            "sh",
            "-c",
            f"test -s {MANIFEST} && gzip -c {MANIFEST} | base64 | tr -d '\\n'",
        ).strip()
        code = (self.root / "governance" / "ingest.py").read_text()
        dbt = render_configmap("dbt-manifest", namespace, {})
        dbt["binaryData"] = {"manifest.json.gz": manifest}
        self.apply(render_configmap("ingest-code", namespace, {"ingest.py": code}), dbt)
        # a Job's pod template is immutable: replace the previous run (its logs go with it)
        self.kubectl("-n", namespace, "delete", "job", INGEST_JOB, "--ignore-not-found", "--wait=true")
        self.kubectl("-n", namespace, "apply", "-f", "-", stdin=job)
        print(f"job/{INGEST_JOB} started; it takes a few minutes", flush=True)
        for _ in range(attempts):
            status = json.loads(self.kubectl("-n", namespace, "get", "job", INGEST_JOB, "-o", "json"))["status"]
            done = {c["type"] for c in status.get("conditions", []) if c["status"] == "True"}
            if done & {"Complete", "Failed"}:
                break
            time.sleep(pause)
        else:
            raise Refused(f"job/{INGEST_JOB} did not finish: kubectl -n {namespace} describe job {INGEST_JOB}")
        print(self.kubectl("-n", namespace, "logs", f"job/{INGEST_JOB}", "-c", INGEST_JOB, "--tail=200"), end="")
        if "Complete" not in done:
            raise Refused(f"job/{INGEST_JOB} failed (log above)")
