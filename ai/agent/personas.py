"""Keycloak roles -> Cube persona (ADR-0008 s3). Exactly one `chat-<persona>` role; the auditor never gets a token."""

from __future__ import annotations

import os
from collections.abc import Iterable, Mapping

ROLE_PREFIX = "chat-"
NOT_AGENT_PERSONAS = ("data_engineer",)  # same exclusion as cube.js; the auditor is not in the list at all


def agent_personas(env: Mapping[str, str] | None = None) -> tuple[str, ...]:
    """The personas the chat may act as: CUBE_SQL_PERSONAS (.env) minus NOT_AGENT_PERSONAS, mirroring cube.js."""
    env = os.environ if env is None else env
    listed = [p.strip() for p in env.get("CUBE_SQL_PERSONAS", "").split(",") if p.strip()]
    return tuple(p for p in listed if p not in NOT_AGENT_PERSONAS and p != "auditor")


class PersonaError(Exception):
    """The user has no chat persona or the persona is refused."""


def persona_from_roles(roles: Iterable[str] | None) -> str:
    found = sorted({r[len(ROLE_PREFIX) :] for r in (roles or []) if isinstance(r, str) and r.startswith(ROLE_PREFIX)})
    if not found:
        raise PersonaError("this account has no chat access")
    if len(found) > 1:
        raise PersonaError(f"ambiguous chat roles: {', '.join(found)}")
    persona = found[0]
    if persona == "auditor":
        raise PersonaError("the auditor has no chat access")
    if persona not in agent_personas():
        raise PersonaError(f"unknown persona: {persona}")
    return persona
