"""Keycloak roles -> Cube persona (ADR-0008 s3). Exactly one `chat-<persona>` role; the auditor never gets a token."""

from __future__ import annotations

from collections.abc import Iterable

ROLE_PREFIX = "chat-"
PERSONAS = ("analyst", "regional_analyst", "data_scientist", "business_user")  # same allow-list as cube.js; no auditor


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
    if persona not in PERSONAS:
        raise PersonaError(f"unknown persona: {persona}")
    return persona
