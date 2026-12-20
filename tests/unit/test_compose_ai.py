"""Static checks of the `ai` profile and the pgvector Postgres image (issue #209, ADR-0008). No Docker needed."""

import re
import tomllib
from pathlib import Path

from scripts import budget, gen_env

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = ROOT / "deploy" / "compose"
IMAGES_DIR = ROOT / "deploy" / "images"
COMPOSE = (COMPOSE_DIR / "docker-compose.yml").read_text()
_text = COMPOSE.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
_parts = re.split(r"^  ([a-z][a-z0-9-]*):\n", _text, flags=re.M)
SERVICES = dict(zip(_parts[1::2], _parts[2::2], strict=True))
AI = {n: b for n, b in SERVICES.items() if "profiles: [ai]" in b}
PORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())


def mem(body: str) -> int:
    return budget.parse_mem(re.search(r"mem_limit: (\S+)", body).group(1))


def test_ai_profile_members_limits_and_budget():
    assert {n: mem(b) // 2**20 for n, b in AI.items()} == {"chat": 1024, "rag-index": 768}
    assert sum(map(mem, AI.values())) / budget.GIB <= budget.load_table().profiles["ai"]


def test_chat_is_the_only_published_port_and_binds_loopback():
    assert {n for n, b in AI.items() if "ports:" in b} == {"chat"}
    assert '"127.0.0.1:${PORT_CHAT:?run make env}:${CPORT_CHAT:?run make env}"' in AI["chat"]
    assert PORTS["profiles"]["ai"]["chat"] == 8501 == PORTS["container"]["chat"]


def test_images_are_pinned_and_chat_has_a_health_check():
    assert "healthcheck:" in AI["chat"]
    for name in ("postgres/Dockerfile", "ai/Dockerfile"):
        first = re.search(r"^FROM (\S+)", (IMAGES_DIR / name).read_text(), re.M).group(1)
        assert re.search(r":[^@]+@sha256:[0-9a-f]{64}$", first), name


def test_pgvector_is_pinned_to_a_tag_and_a_commit_on_the_alpine_base():
    dockerfile = (IMAGES_DIR / "postgres" / "Dockerfile").read_text()
    assert "postgres:17.12-alpine@sha256:" in dockerfile
    assert "PGVECTOR_TAG=v0.8.7" in dockerfile and re.search(r"PGVECTOR_COMMIT=[0-9a-f]{40}", dockerfile)
    assert "pgvector/pgvector" not in COMPOSE  # the Debian image would break the existing volume's collation
    assert "build:" in SERVICES["postgres"] and "postgres-data:/var/lib/postgresql/data" in SERVICES["postgres"]


def test_agent_secret_is_separate_from_the_cube_secret_and_generated():
    assert {"AI_AGENT_JWT_SECRET", "RAG_DB_PASSWORD"} <= set(gen_env.LATE_SECRETS)
    assert "AI_AGENT_JWT_SECRET" in AI["chat"] and "AI_AGENT_JWT_SECRET" not in AI["rag-index"]
    assert "${CUBE_API_SECRET" not in AI["chat"]
    example = gen_env.read_values((ROOT / ".env.example").read_text())
    assert example["AI_AGENT_JWT_SECRET"] == ""  # empty in the template, so gen_env.py generates it
