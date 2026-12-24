"""Keeps secrets and local paths out of the walkthrough's cast and screenshots (issue #319)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SECRET_NAME = re.compile(r"PASSWORD|SECRET|TOKEN|CREDENTIAL|_KEY(_|$)")
JWT = re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]*")
MASK = "[redacted]"


def secret_values(env: Mapping[str, str]) -> list[str]:
    """The values of the secret-named variables, longest first; short ones are settings, not secrets."""
    found = {v for k, v in env.items() if SECRET_NAME.search(k) and len(v) >= 6}
    return sorted(found, key=len, reverse=True)


def leaks(text: str, secrets: list[str]) -> int:
    """How many distinct secrets (values or JSON web tokens) the text holds; never says which."""
    return sum(s in text for s in secrets) + len(set(JWT.findall(text)))


def redact(text: str, secrets: list[str], home: str | None = None) -> str:
    for secret in secrets:
        text = text.replace(secret, MASK)
    text = JWT.sub(MASK, text)
    # the checkout and the home directory name the person who recorded; a path cut off by an error message counts too
    text = re.sub(r"[^\s'\"=:]*/lakehouse-lab(-wt/[\w-]+)?(?=[/\s'\":]|$)", "lakehouse-lab", text)
    return text.replace(home or str(Path.home()), "~")
