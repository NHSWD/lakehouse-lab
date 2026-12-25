"""Smoke checks of the ai profile."""

from __future__ import annotations

import http.client
import os

from ..common import ns
from .base import SmokeBase, script


class AiSmoke(SmokeBase):
    def ai(self) -> None:
        self.ready("ai")
        self.c.kubectl(
            "-n", ns("ai"), "wait", "--for=condition=complete", "job/ai-db", "job/rag-index", "--timeout=60s"
        )  # noqa: E501
        self.py("ai", "deploy/chat", script("chat_health.py"))
        self.ok("chat healthy, ai-db and rag-index completed")
        self.get(self.url("chat", "/_stcore/health"))
        self.ok("chat answers on the forwarded 127.0.0.1 port")
        self.websocket_accepts_other_cookies()

        def psql(db: str, sql: str) -> str:
            return self.sh("core", "sts/postgres", script("psql.sh"), db, sql).strip()

        version = psql("rag", "SELECT extversion FROM pg_extension WHERE extname='vector'")
        if version != "0.8.7":
            self.fail(f"pgvector version {version!r} (want 0.8.7)")
        self.ok(f"pgvector {version} in the core Postgres (database rag)")
        if int(psql("polaris", "SELECT count(*) FROM pg_database") or 0) < 3:
            self.fail("core databases missing after the image change")
        self.ok("existing databases still present")
        self.ollama()

    def websocket_accepts_other_cookies(self) -> None:
        """Cookies ignore the port, so the handshake carries those of every UI on localhost (#434)."""
        # http.client, because urllib sends "Connection: close" and so cannot ask for an upgrade
        conn = http.client.HTTPConnection("localhost", self.host_ports["chat"], timeout=30)
        headers = {
            "Connection": "Upgrade",
            "Upgrade": "websocket",
            "Sec-WebSocket-Version": "13",
            "Sec-WebSocket-Key": "dGhlIHNhbXBsZSBub25jZQ==",  # the sample key of RFC 6455
            "Origin": self.url("chat"),
            "Cookie": f"other={'x' * 12000}",  # about what the other UIs add
        }
        try:
            conn.request("GET", "/_stcore/stream", headers=headers)
            status = conn.getresponse().status
        except (OSError, http.client.HTTPException) as e:
            self.fail(f"chat websocket: {e}")
        finally:
            conn.close()
        if status != 101:
            self.fail(f"chat websocket: HTTP {status} with the cookies of the other UIs, want 101")
        self.ok("chat websocket accepts the cookies of the other UIs")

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
