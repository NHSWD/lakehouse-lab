"""Smoke checks of the ai profile."""

from __future__ import annotations

import os

from ..common import ns
from .base import SmokeBase


class AiSmoke(SmokeBase):
    def ai(self) -> None:
        self.ready("ai")
        self.c.kubectl(
            "-n", ns("ai"), "wait", "--for=condition=complete", "job/ai-db", "job/rag-index", "--timeout=60s"
        )  # noqa: E501
        self.py(
            "ai",
            "deploy/chat",
            "import urllib.request as u\nassert u.urlopen('http://localhost:8501/_stcore/health', timeout=10).status == 200\n",  # noqa: E501
        )  # noqa: E501
        self.ok("chat healthy, ai-db and rag-index completed")
        self.get(self.url("chat", "/_stcore/health"))
        self.ok("chat answers on the forwarded 127.0.0.1 port")

        def psql(db: str, sql: str) -> str:
            return self.sh("core", "sts/postgres", f'psql -U postgres -d {db} -Atc "{sql}"').strip()

        version = psql("rag", "SELECT extversion FROM pg_extension WHERE extname='vector'")
        if version != "0.8.7":
            self.fail(f"pgvector version {version!r} (want 0.8.7)")
        self.ok(f"pgvector {version} in the core Postgres (database rag)")
        if int(psql("polaris", "SELECT count(*) FROM pg_database") or 0) < 3:
            self.fail("core databases missing after the image change")
        self.ok("existing databases still present")
        self.ollama()

    def ollama(self) -> None:
        """Ollama runs on the host; CI has no model and sets SMOKE_AI_OLLAMA=skip."""
        if os.environ.get("SMOKE_AI_OLLAMA") == "skip":
            print("skip: Ollama (SMOKE_AI_OLLAMA=skip)")
            return
        tags = self.get("http://127.0.0.1:11434/api/tags")
        for model in (self.env["OLLAMA_CHAT_MODEL"], self.env["OLLAMA_EMBED_MODEL"]):
            if f'"{model}' not in tags:
                self.fail(f"Ollama model {model} not pulled (ollama pull {model})")
            self.ok(f"Ollama model {model} pulled")
