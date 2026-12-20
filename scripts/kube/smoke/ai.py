"""Smoke checks of the ai profile."""

from __future__ import annotations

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
