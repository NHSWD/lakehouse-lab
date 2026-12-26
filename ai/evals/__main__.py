"""`python -m ai.evals --replay|--live`: run the eval suite and print the report. Exit 1 below the bar (ADR-0008 s7).

--live (make eval-ai): the agent runs on the Ollama model against the running Cube, and the reference rows come from
a direct Trino query on gold. It needs `make up PROFILES=ai,bi` + `make forward`
(the reference is read over HTTPS as the svc-e2e service account).
--replay (CI): FakeProvider-style scripted model and recorded rows, no network, no tracing.
LangSmith: with the LANGSMITH_TRACING flag on and a key (opt-in, ADR-0009 s4) each case becomes a redacted trace in the
`lakehouse-evals` project, tagged with the case id and kind. It is off otherwise and never used in replay.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from ai.agent import tracing
from ai.evals import harness
from ai.llm.factory import get_chat_model

ROOT = Path(__file__).resolve().parents[2]


def load_env() -> None:
    from scripts import labconfig

    declared = labconfig.defaults(ROOT)  # ports and settings are Flipt's: they replace what the shell holds
    for k, v in labconfig.load(ROOT, derived=False).items():  # derived values are for pods (cluster addresses)
        if k in declared:
            os.environ[k] = v
        else:
            os.environ.setdefault(k, v)


@contextmanager
def flipt_url() -> Iterator[None]:
    """Let the flags be read from the cluster's Flipt, through a port-forward of its own (ADR-0018)."""
    from scripts import labconfig

    if "FLIPT_URL" in os.environ:
        yield
        return
    labflipt = labconfig.labflipt()
    if labflipt.reading(ROOT).state != "ok":  # raises where an installed Flipt cannot be read
        raise labconfig.ConfigError("there is no Flipt to read the flags from: run make up")
    with labflipt.connect(int(os.environ["CPORT_FLIPT"])) as url:
        os.environ["FLIPT_URL"] = url
        try:
            yield
        finally:
            del os.environ["FLIPT_URL"]


def host_env() -> None:
    """The .env addresses are container addresses; the eval runs on the host."""
    env = os.environ
    env["OLLAMA_URL"] = env.get("OLLAMA_URL", "").replace("host.docker.internal", "127.0.0.1")
    env.setdefault("CUBE_URL", f"http://127.0.0.1:{env['PORT_CUBE_API']}")


def service_token() -> str:
    """Access token of the `svc-e2e` service account (full read access), for a Trino that requires a login."""
    import urllib.parse
    import urllib.request

    env = os.environ
    url = f"http://127.0.0.1:{env['PORT_KEYCLOAK']}/realms/{env['KEYCLOAK_REALM']}/protocol/openid-connect/token"
    form = {"grant_type": "client_credentials", "client_id": "svc-e2e", "client_secret": env["KEYCLOAK_SVC_E2E_SECRET"]}
    with urllib.request.urlopen(
        urllib.request.Request(url, data=urllib.parse.urlencode(form).encode()), timeout=30
    ) as r:
        return json.load(r)["access_token"]


def trino_connection():
    """Reads gold over HTTPS as svc-e2e."""
    from trino.auth import JWTAuthentication
    from trino.dbapi import connect

    env = os.environ
    return connect(
        host="127.0.0.1",
        port=int(env["PORT_TRINO_HTTPS"]),
        http_scheme="https",
        auth=JWTAuthentication(service_token()),
        verify=str(ROOT / "deploy" / "config" / "tls" / "ca.pem"),
        user="service-account-svc-e2e",  # Trino takes the user from the token
        catalog=env["POLARIS_CATALOG"],
        schema="gold",
    )


def trino_reference(sql: str) -> list[list]:
    cur = trino_connection().cursor()
    cur.execute(sql)
    return [[harness.norm(v) for v in row] for row in cur.fetchall()]


def live_maker(model):
    def make(case: dict):
        cube = harness.RecordingCube.from_env()
        reference = trino_reference(case["sql"]) if "sql" in case else None
        return model, cube, reference

    return make


@contextmanager
def _trace(case: dict):
    from langsmith.run_helpers import tracing_context

    with tracing_context(tags=["eval", case["kind"]], metadata={"case": case["id"], "kind": case["kind"]}):
        yield


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m ai.evals")
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--replay", action="store_true")
    mode.add_argument("--live", action="store_true")
    ap.add_argument("--json", help="also write the full results to this file")
    args = ap.parse_args(argv)
    cases = harness.load_cases()
    if args.replay:
        os.environ.setdefault(
            "CUBE_SQL_PERSONAS", "data_engineer,analyst,regional_analyst,business_user,data_scientist"
        )
        make = harness.replay_maker(json.loads(harness.RECORDINGS.read_text()))
        with tracing.scope(tracing.EVALS_PROJECT, env={}):  # CI never traces
            traced, results = False, harness.run_all(cases, make, None)
    else:
        load_env()
        host_env()
        with flipt_url(), tracing.scope(tracing.EVALS_PROJECT) as traced:
            make = live_maker(get_chat_model())
            results = harness.run_all(cases, make, _trace if traced else None)
    summary = harness.summarise(results)
    print(harness.report(results, summary))
    print(f"tracing: {'LangSmith project ' + tracing.EVALS_PROJECT if traced else 'off'}")
    if args.json:
        Path(args.json).write_text(harness.as_json(results, summary))
    return 0 if summary["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
