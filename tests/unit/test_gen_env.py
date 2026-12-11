import re
import stat
from pathlib import Path

from scripts import gen_env

ROOT = Path(__file__).resolve().parents[2]
NAMES = [
    "POSTGRES_PASSWORD",
    "POLARIS_DB_PASSWORD",
    "DAGSTER_DB_PASSWORD",
    "POLARIS_ROOT_CLIENT_ID",
    "POLARIS_ROOT_CLIENT_SECRET",
    "POLARIS_PIPELINE_CLIENT_ID",
    "POLARIS_PIPELINE_CLIENT_SECRET",
    "S3_ACCESS_KEY",
    "S3_SECRET_KEY",
]


NON_SECRET = {"S3_ENDPOINT": "http://seaweedfs-s3:8333", "S3_REGION": "us-east-1"}


def test_example_names_are_the_adr_0003_contract():
    names = re.findall(r"^([A-Z][A-Z0-9_]*)=", (ROOT / ".env.example").read_text(), re.M)
    assert names == NAMES + list(NON_SECRET)  # the nine ADR s4 secrets, then the two non-secret client settings


def test_creates_0600_with_values_and_never_overwrites(tmp_path, capsys):
    env = tmp_path / ".env"
    assert gen_env.main(["--example", str(ROOT / ".env.example"), "--env", str(env)]) == 0
    assert stat.S_IMODE(env.stat().st_mode) == 0o600
    values = dict(line.split("=", 1) for line in env.read_text().splitlines() if "=" in line and line[0] != "#")
    assert list(values) == NAMES + list(NON_SECRET)
    assert {k: values[k] for k in NON_SECRET} == NON_SECRET
    secrets_ = [values[n] for n in NAMES]
    assert all(len(v) >= 20 for v in secrets_) and len(set(secrets_)) == len(NAMES)
    before = env.read_text()
    assert gen_env.main(["--example", str(ROOT / ".env.example"), "--env", str(env)]) == 0
    assert env.read_text() == before
    assert "left untouched" in capsys.readouterr().out


def test_gitignore_covers_env():
    assert re.search(r"^\.env$", (ROOT / ".gitignore").read_text(), re.M)
