"""Cube REST client: agent token, /meta, query validation and /load (ADR-0008 s2, s3; ADR-0009 s2).

The token is signed with AI_AGENT_JWT_SECRET (never CUBE_API_SECRET), lives 5 minutes at most and is minted per call.
The agent never talks to Trino and never uses the SQL API.
"""

from __future__ import annotations

import difflib
import os
import time
from typing import Any

import httpx
import jwt

from ai.agent.personas import agent_personas

AGENT = "ai-agent"
TOKEN_TTL_S = 300
MAX_LIMIT = 1000
QUERY_KEYS = {"measures", "dimensions", "filters", "timeDimensions", "order", "limit"}
OPERATORS = {
    "equals", "notEquals", "contains", "notContains", "startsWith", "notStartsWith", "endsWith", "notEndsWith",
    "gt", "gte", "lt", "lte", "set", "notSet", "inDateRange", "notInDateRange", "beforeDate", "beforeOrOnDate",
    "afterDate", "afterOrOnDate",
}  # fmt: skip


class CubeError(Exception):
    """A refused or failed Cube call; the message is safe to show the model (no token, no values)."""


def mint_token(persona: str, secret: str, now: float | None = None) -> str:
    if persona not in agent_personas():
        raise CubeError(f"persona not allowed for the agent: {persona}")
    if not secret:
        raise CubeError("AI_AGENT_JWT_SECRET is not set")
    iat = int(now if now is not None else time.time())
    return jwt.encode(
        {"user": persona, "agent": AGENT, "iat": iat, "exp": iat + TOKEN_TTL_S}, secret, algorithm="HS256"
    )


def members(meta: dict) -> dict[str, dict]:
    """`{cube.member: {"kind": measure|dimension, "type": ...}}` from a /meta payload."""
    found: dict[str, dict] = {}
    for cube in meta.get("cubes", []):
        for kind in ("measures", "dimensions"):
            for m in cube.get(kind, []):
                found[m["name"]] = {"kind": kind[:-1], "type": m.get("type"), "title": m.get("shortTitle")}
    return found


def _check(name: Any, known: dict[str, dict], kinds: tuple[str, ...], errors: list[str]) -> None:
    if not isinstance(name, str) or name not in known:
        hint = difflib.get_close_matches(str(name), list(known), n=2)
        errors.append(f"unknown member {name!r}" + (f" (did you mean {', '.join(hint)}?)" if hint else ""))
    elif known[name]["kind"] not in kinds:
        errors.append(f"{name} is a {known[name]['kind']}, expected {' or '.join(kinds)}")


def validate_query(query: Any, meta: dict) -> tuple[dict, list[str]]:
    """Check a model-written Cube query against /meta. Returns the (limit-capped) query and the list of problems."""
    if not isinstance(query, dict):
        return {}, ["the query must be a JSON object"]
    known, errors = members(meta), []
    extra = set(query) - QUERY_KEYS
    if extra:
        errors.append(f"unsupported keys: {', '.join(sorted(extra))}")
    for name in query.get("measures", []):
        _check(name, known, ("measure",), errors)
    for name in query.get("dimensions", []):
        _check(name, known, ("dimension",), errors)
    if not query.get("measures") and not query.get("dimensions"):
        errors.append("give at least one measure or dimension")
    for f in query.get("filters", []):
        if not isinstance(f, dict) or f.get("operator") not in OPERATORS:
            errors.append(f"bad filter {f!r}: needs member, operator in {sorted(OPERATORS)[:6]}... and values")
            continue
        _check(f.get("member"), known, ("measure", "dimension"), errors)
    for td in query.get("timeDimensions", []):
        _check(td.get("dimension") if isinstance(td, dict) else None, known, ("dimension",), errors)
    order = query.get("order") or {}
    for name in order if isinstance(order, dict) else []:
        _check(name, known, ("measure", "dimension"), errors)
    limit = query.get("limit", MAX_LIMIT)
    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
        errors.append("limit must be a positive integer")
        limit = MAX_LIMIT
    return {**query, "limit": min(limit, MAX_LIMIT)}, errors


# Why not a library: Cube ships no official Python client; the third-party ones (cube-http-client, CubeJsClient,
# cubejsclientasync) are small single-maintainer projects, and LangChain's CubeSemanticLoader (langchain-community)
# only reads /meta with one static token. We need a fresh short-lived per-persona token on every call, query validation
# against /meta, the "Continue wait" polling and no CUBE_API_SECRET: about 100 lines on httpx, which is already a dependency.
class CubeClient:
    def __init__(self, base_url: str, agent_secret: str, http: httpx.Client | None = None, timeout: float = 120.0):
        self.base_url = base_url.rstrip("/")
        self.secret = agent_secret
        self.http = http or httpx.Client(timeout=30.0)
        self.deadline_s = timeout

    @classmethod
    def from_env(cls, env=None) -> CubeClient:
        env = os.environ if env is None else env
        return cls(env.get("CUBE_URL", "http://cube:4000"), env.get("AI_AGENT_JWT_SECRET", ""))

    def _call(self, method: str, path: str, persona: str, **kwargs: Any) -> dict:
        headers = {"Authorization": mint_token(persona, self.secret)}
        deadline = time.monotonic() + self.deadline_s
        while True:
            try:
                r = self.http.request(method, f"{self.base_url}/cubejs-api/v1/{path}", headers=headers, **kwargs)
            except httpx.HTTPError as e:
                raise CubeError(f"Cube is unreachable ({type(e).__name__})") from None
            body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
            if r.status_code == 200 and body.get("error") == "Continue wait":
                if time.monotonic() > deadline:
                    raise CubeError("Cube query timed out")
                time.sleep(1)
                continue
            if r.status_code != 200:
                raise CubeError(f"Cube answered HTTP {r.status_code}: {str(body.get('error', ''))[:200]}")
            return body

    def meta(self, persona: str) -> dict:
        return self._call("GET", "meta", persona)

    def load(self, query: dict, persona: str) -> dict:
        return self._call("POST", "load", persona, json={"query": query})
