"""dlt pipeline: shop REST API -> Parquet files in the landing bucket, plus their manifests (ADR-0005 s2, s3).

    rest_api source (page-number pagination, incremental on `updated_at`, `append`) -> dlt `filesystem` destination
    -> `shop/<entity>/dt=YYYY-MM-DD/<load_id>.<file_id>.parquet` (dt = load date)

dlt keeps its incremental state in the destination (`shop/_dlt_pipeline_state/`), so a fresh container carries on from
the last cursor. 429 answers are retried by dlt's HTTP client, which honours `Retry-After`.

dlt's load metadata holds no file names, row counts or checksums, so `sync_manifests` builds the cumulative
manifests (`_manifests/<entity>/manifest.json`, same shape as the batch sources, plus `load_ids`). Each call adds
the files of every
completed dlt load (one with a `_dlt_loads` record) whose id the manifest does not list yet, so a crash between the load
and the manifest loses nothing: the next run adds them first. A file removed from a recorded load is not re-added.
Readers must never touch the `_dlt_*` folders.

Needs `dlt[filesystem,parquet]` and, for row counts, pyarrow (both in the code-location image). Importing this module
needs neither: `dlt` is imported inside the functions that use it.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
from collections.abc import Callable, Mapping

import featureflags
from ingestion import landing, shop

SOURCE = "shop"
ENTITIES = ("customers", "products")
PAGE_SIZE = 500
LOADER_FILE_FORMAT = "parquet"  # pass to every run
INITIAL_CURSOR = "1970-01-01T00:00:00Z"
# dt is the load date; the load id and file id make every file name unique
LAYOUT = "{table_name}/dt={YYYY}-{MM}-{DD}/{load_id}.{file_id}.{ext}"
_DATA_FILE = re.compile(
    rf"^{SOURCE}/(?P<entity>[a-z_]+)/dt=\d{{4}}-\d{{2}}-\d{{2}}/(?P<load_id>\d+\.\d+)\.\w+\.parquet$"
)


def source(base_url: str, day: int = 0):
    """The dlt source: customers and products, incremental on `updated_at`; `day` is the simulated day (as_of_day)."""
    from dlt.sources.rest_api import rest_api_source

    cursor = {"type": "incremental", "cursor_path": "updated_at", "initial_value": INITIAL_CURSOR}
    return rest_api_source(
        {
            "client": {
                "base_url": base_url.rstrip("/") + "/",
                "paginator": {"type": "page_number", "base_page": 1, "total_path": "total_pages"},
            },
            "resource_defaults": {
                "write_disposition": "append",
                "endpoint": {"data_selector": "data", "params": {"page_size": PAGE_SIZE, "as_of_day": day}},
            },
            "resources": [
                {"name": name, "endpoint": {"path": name, "params": {"updated_since": cursor}}} for name in ENTITIES
            ],
        },
        name=SOURCE,
    )


def apply_telemetry(env: Mapping[str, str]) -> None:
    """Start dlt's telemetry as the RUNTIME__DLTHUB_TELEMETRY flag says (ADR-0018), replacing what `import dlt` set up.
    Off still counts as started, or dlt would start it again with its own default, which is on."""
    from dlt.common.configuration import resolve_configuration
    from dlt.common.configuration.specs import RuntimeConfiguration
    from dlt.common.runtime.telemetry import start_telemetry, stop_telemetry

    config = resolve_configuration(RuntimeConfiguration())
    config.dlthub_telemetry = False
    stop_telemetry()
    start_telemetry(config)  # off first: if Flipt cannot be read, the run fails with nothing sent
    config.dlthub_telemetry = featureflags.dlt_telemetry(env)
    stop_telemetry()
    start_telemetry(config)


def pipeline(env: Mapping[str, str], pipelines_dir: str | None = None):
    """The dlt pipeline writing Parquet to the landing bucket (path-style S3, static key), or to `file://` in tests."""
    import dlt

    bucket = env["S3_BUCKET_LANDING"]
    if bucket.startswith("file://"):
        destination = dlt.destinations.filesystem(bucket_url=bucket, layout=LAYOUT)
    else:
        missing = [k for k in landing.S3_ENV if not env.get(k)]
        if missing:
            raise ValueError(f"missing environment variables: {', '.join(missing)}")
        destination = dlt.destinations.filesystem(
            bucket_url=f"s3://{bucket}",
            layout=LAYOUT,
            credentials={
                "aws_access_key_id": env["S3_ACCESS_KEY"],
                "aws_secret_access_key": env["S3_SECRET_KEY"],
                "endpoint_url": env["S3_ENDPOINT"],
                "region_name": env["S3_REGION"],
            },
        )
    apply_telemetry(env)  # before the first thing dlt reports, which is the pipeline's creation
    return dlt.pipeline(
        pipeline_name=SOURCE,
        destination=destination,
        dataset_name=SOURCE,
        pipelines_dir=pipelines_dir,
    )


def list_keys(sink, prefix: str) -> list[str]:
    """Keys under `prefix`, sorted. Works for S3Sink (paginated listing) and LocalSink (directory walk)."""
    if isinstance(sink, landing.S3Sink):
        keys, token = [], None
        while True:
            args = {"Bucket": sink.bucket, "Prefix": prefix} | ({"ContinuationToken": token} if token else {})
            page = sink.client.list_objects_v2(**args)
            keys += [o["Key"] for o in page.get("Contents", [])]
            token = page.get("NextContinuationToken")
            if not token:
                return sorted(keys)
    return sorted(p.relative_to(sink.root).as_posix() for p in (sink.root / prefix).rglob("*") if p.is_file())


def parquet_rows(data: bytes) -> int:
    import pyarrow.parquet as pq

    return pq.read_metadata(io.BytesIO(data)).num_rows


def completed_loads(sink) -> set[str]:
    """Ids of the dlt loads that finished (`_dlt_loads/<schema>__<load_id>.jsonl` exists)."""
    ids = set()
    for key in list_keys(sink, f"{SOURCE}/_dlt_loads/"):
        name = key.rsplit("/", 1)[-1]
        if name.endswith(".jsonl") and "__" in name:
            ids.add(name[: -len(".jsonl")].rsplit("__", 1)[1])
    return ids


def sync_manifests(sink, count_rows: Callable[[bytes], int] = parquet_rows) -> dict[str, dict]:
    """Add the files of completed, not yet recorded dlt loads to each entity's manifest; returns the manifests.

    Writes a manifest only when it changes. `invalid_injected` and `duplicates_injected` come from the generator
    (`shop.injected`): the API serves the same invalid records every day, and dlt's incremental never reloads a record.
    """
    by_load: dict[str, dict[str, list[str]]] = {}
    for key in list_keys(sink, f"{SOURCE}/"):
        m = _DATA_FILE.match(key)
        if m and m["entity"] in ENTITIES:
            by_load.setdefault(m["load_id"], {}).setdefault(m["entity"], []).append(key)
    done = completed_loads(sink)
    manifests = {}
    for entity in ENTITIES:
        old = landing.read_manifest(sink, entity) or {}
        files = list(old.get("files", []))
        known = {f["key"] for f in files}
        recorded = set(old.get("load_ids", []))
        for load_id in sorted(done - recorded):
            for key in by_load.get(load_id, {}).get(entity, []):
                if key in known:
                    raise ValueError(f"{key} is listed twice: {landing.RESET_HINT}")
                data = sink.get(key)
                files.append({"key": key, "rows": count_rows(data), "sha256": hashlib.sha256(data).hexdigest()})
        man = {
            "invalid_injected": sum(shop.injected(entity).values()),
            "duplicates_injected": 0,
            "load_ids": sorted(recorded | done),
            "files": files,
            "rows_written": sum(f["rows"] for f in files),
        }
        manifests[entity] = man
        if not files:
            continue  # nothing landed yet: no manifest, so bronze fails with "manifest not found"
        data = (json.dumps(man, indent=2, sort_keys=True) + "\n").encode()
        if sink.find(landing.manifest_key(entity)) != data:
            sink.put(landing.manifest_key(entity), data)
    return manifests
