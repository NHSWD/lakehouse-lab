"""M5 (issue #213): every persona logs in to the chat through Keycloak, asks a question and sees the persona, the answer
and the generated Cube query; the auditor is refused.

Needs the stack up with `etl`, `governance`, `bi` and `ai`, the pipeline run, Ollama and Chromium for Playwright:
    uv run --group e2e playwright install chromium
    uv run --group e2e pytest tests/e2e/test_chat_m5.py
Reads LAKEHOUSE_ENV_FILE (default: the repo-root .env). Not part of `make test` (testpaths is tests/unit).
"""

from __future__ import annotations

import os
import re
from pathlib import Path

import pytest

from scripts.gen_env import read_values

pytest.importorskip("playwright")

ROOT = Path(__file__).resolve().parents[2]
ENV = read_values(Path(os.environ.get("LAKEHOUSE_ENV_FILE", ROOT / ".env")).read_text())
CHAT = f"http://localhost:{ENV['PORT_CHAT']}"
PERSONAS = ("regional_analyst", "analyst", "data_scientist", "business_user")
QUESTION = "What is the total revenue by customer country?"
ANSWER_TIMEOUT = 600_000  # ms: a local 7B model on the first question loads the weights


def login(page, persona: str) -> None:
    page.goto(CHAT)
    page.get_by_role("button", name="Log in with Keycloak").click()
    page.fill("#username", persona)
    page.fill("#password", ENV[f"KEYCLOAK_PERSONA_PASSWORD_{persona.upper()}"])
    page.click("#kc-login")
    page.wait_for_url(re.compile(re.escape(CHAT) + r"/.*"))


@pytest.mark.parametrize("persona", PERSONAS)
def test_persona_asks_and_sees_answer_query_and_persona(persona, page):
    login(page, persona)
    page.get_by_text(f"persona: {persona}").wait_for(timeout=60_000)
    page.get_by_test_id("stChatInputTextArea").fill(QUESTION)
    page.keyboard.press("Enter")
    page.get_by_text(f"Persona: {persona}").wait_for(timeout=ANSWER_TIMEOUT)
    page.get_by_test_id("stCode").first.wait_for(timeout=30_000)  # the query is drawn after the caption
    code = page.get_by_test_id("stCode").all_inner_texts()
    assert code, "the generated Cube query is not shown"
    assert '"measures"' in code[0] or '"dimensions"' in code[0], code[0][:200]


def test_auditor_is_refused(page):
    login(page, "auditor")
    page.get_by_text(re.compile("no chat access")).wait_for(timeout=60_000)
    assert page.get_by_test_id("stChatInputTextArea").count() == 0, "the auditor got a chat input"
