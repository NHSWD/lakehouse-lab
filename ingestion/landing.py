"""The immutable landing bucket (ADR-0005 s1): sinks, cumulative manifests and the write rule.

A run only adds data files and extends the manifest of each entity, `_manifests/<entity>/manifest.json`; it never
deletes or overwrites a data file. Writing the same content again is a no-op; a key that exists with different content
fails the run before anything is written. Data files are written first, manifests last. Corrections go through
`make reset CONFIRM=yes` and a fresh load.

`S3Sink` reads S3_BUCKET_LANDING, S3_ENDPOINT, S3_REGION, S3_ACCESS_KEY and S3_SECRET_KEY, all required and without
defaults; the values live in .env.example. The bucket must exist: it is never created here (SeaweedFS would create it
implicitly on the first write, so it is checked first). `LocalSink` needs none of them.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import NamedTuple, Protocol

S3_ENV = ("S3_BUCKET_LANDING", "S3_ENDPOINT", "S3_REGION", "S3_ACCESS_KEY", "S3_SECRET_KEY")
RESET_HINT = "landing is immutable; to replace the data, run `make reset CONFIRM=yes` and load again"


class DataFile(NamedTuple):
    key: str
    rows: int
    data: bytes


class Sink(Protocol):
    def check(self) -> None: ...

    def find(self, key: str) -> bytes | None: ...

    def put(self, key: str, data: bytes) -> None: ...

    def get(self, key: str) -> bytes: ...


class LocalSink:
    """Writes keys under a local directory (tests, offline runs)."""

    def __init__(self, root: Path) -> None:
        self.root = Path(root)

    def check(self) -> None:
        pass

    def find(self, key: str) -> bytes | None:
        path = self.root / key
        return path.read_bytes() if path.exists() else None

    def put(self, key: str, data: bytes) -> None:
        path = self.root / key
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")  # a crash must not leave a partial file under the final key
        tmp.write_bytes(data)
        tmp.replace(path)

    def get(self, key: str) -> bytes:
        return (self.root / key).read_bytes()


class S3Sink:
    """Writes to the landing bucket (SeaweedFS, path-style). Every setting comes from the environment (S3_ENV)."""

    def __init__(self, env: Mapping[str, str] | None = None, client=None) -> None:
        env = os.environ if env is None else env
        # an injected client brings its own endpoint and credentials
        required = S3_ENV if client is None else S3_ENV[:1]
        missing = [name for name in required if not env.get(name)]
        if missing:
            raise ValueError(f"missing environment variables: {', '.join(missing)}")
        self.bucket = env["S3_BUCKET_LANDING"]
        if client is None:
            import boto3
            from botocore.config import Config as BotoConfig

            client = boto3.client(
                "s3",
                endpoint_url=env["S3_ENDPOINT"],
                aws_access_key_id=env["S3_ACCESS_KEY"],
                aws_secret_access_key=env["S3_SECRET_KEY"],
                region_name=env["S3_REGION"],
                config=BotoConfig(s3={"addressing_style": "path"}),
            )
        self.client = client

    def check(self) -> None:
        """Fail if the bucket is missing (before any write)."""
        from botocore.exceptions import ClientError

        try:
            self.client.head_bucket(Bucket=self.bucket)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code")
            raise RuntimeError(
                f"landing bucket {self.bucket!r} (S3_BUCKET_LANDING) is not accessible (HTTP {code}); "
                "the generator does not create buckets"
            ) from e

    def find(self, key: str) -> bytes | None:
        from botocore.exceptions import ClientError

        try:
            return self.get(key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise

    def put(self, key: str, data: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=data)

    def get(self, key: str) -> bytes:
        return self.client.get_object(Bucket=self.bucket, Key=key)["Body"].read()


def manifest_key(entity: str) -> str:
    # outside `<entity>/` so a read of `<entity>/dt=*` never picks it up
    return f"_manifests/{entity}/manifest.json"


def read_manifest(sink: Sink, entity: str) -> dict | None:
    data = sink.find(manifest_key(entity))
    return None if data is None else json.loads(data)


def commit(sink: Sink, batches: Mapping[str, tuple[dict, list[DataFile]]]) -> dict[str, dict]:
    """Add the files of each entity and extend its manifest; returns the manifests.

    `batches` maps entity -> (header, files), where `files` is everything the entity should hold, already landed or not,
    and `header` holds the totals over those files. Every conflict is found before the first write.
    """
    manifests, missing = {}, []
    for entity, (header, files) in batches.items():
        listed = {f["key"]: f["sha256"] for f in (read_manifest(sink, entity) or {}).get("files", [])}
        entries = []
        for f in files:
            digest = hashlib.sha256(f.data).hexdigest()
            landed = sink.find(f.key)
            if (landed is not None and landed != f.data) or listed.get(f.key, digest) != digest:
                raise ValueError(f"{f.key} exists with different content: {RESET_HINT}")
            if landed is None:
                missing.append(f)
            entries.append({"key": f.key, "rows": f.rows, "sha256": digest})
        dropped = sorted(listed.keys() - {f.key for f in files})
        if dropped:
            raise ValueError(f"manifest of {entity} lists {dropped[0]}, which this run does not produce: {RESET_HINT}")
        manifests[entity] = header | {"files": entries, "rows_written": sum(f.rows for f in files)}
    for f in missing:
        sink.put(f.key, f.data)
    for entity, man in manifests.items():
        data = (json.dumps(man, indent=2, sort_keys=True) + "\n").encode()
        if sink.find(manifest_key(entity)) != data:
            sink.put(manifest_key(entity), data)
    return manifests


def verify_landing(sink: Sink, entity: str) -> dict:
    """Check the landed files against the manifest (checksums, row total); returns the manifest."""
    man = json.loads(sink.get(manifest_key(entity)))
    for f in man["files"]:
        if hashlib.sha256(sink.get(f["key"])).hexdigest() != f["sha256"]:
            raise ValueError(f"landing file {f['key']} does not match its manifest checksum")
    rows = sum(f["rows"] for f in man["files"])
    if not man["files"] or rows != man["rows_written"]:
        raise ValueError(
            f"landing manifest is inconsistent: files add up to {rows}, rows_written {man['rows_written']}"
        )
    return man
