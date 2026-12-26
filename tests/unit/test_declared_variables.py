"""Every variable the code reads is declared in deploy/ports.toml, settings.toml or secrets.toml, or listed here."""

import ast
import re
import subprocess
from pathlib import Path

from scripts import labconfig
from scripts.kube.render import derived_env

ROOT = Path(__file__).resolve().parents[2]
NAME = re.compile(r"[A-Z][A-Z0-9_]+")
ENV_LIKE = re.compile(r"(^|[._])(os\.environ|environ|env|values)$")
READER = re.compile(r"(^|[._])_?(getenv|need|require|required|env|setting)$")
DEFAULT = "optional tuning knob of a program, with its default in the code"
CHART = "set by the chart or the image of its workload, not read from the configuration"
HOST = "given on the command line or by the shell to a host script, never part of the configuration"
USER = "optional override a user may add to .env (labconfig.OPTIONAL)"
EXCEPTIONS = {
    "AI_TURN_LOG": DEFAULT,
    "CHAT_HOME": DEFAULT,
    "CLICKSTREAM_EVENTS": DEFAULT,
    "CLICKSTREAM_MAX_OFFSETS": DEFAULT,
    "DAGSTER_EXPORTER_PORT": DEFAULT,
    "DAGSTER_INTERVAL_SECONDS": DEFAULT,
    "TRINO_INTERVAL_SECONDS": DEFAULT,
    "AUDIT_CATALOG": DEFAULT,
    "AUDIT_WRITER_PORT": DEFAULT,
    "KEYCLOAK_EVENTS_URL": DEFAULT,
    "TRINO_URL": DEFAULT,
    "DAGSTER_URL": DEFAULT,
    "OPENMETADATA_API": DEFAULT,
    "SUPERSET_URL": DEFAULT,
    "DBT_MANIFEST": DEFAULT,
    "RAG_DB_HOST": DEFAULT,
    "REPO_ROOT": DEFAULT,
    "SHOP_SEED": DEFAULT,
    "CUBEJS_API_SECRET": "set by the cube chart from the declared CUBE_API_SECRET",
    "CUBEJS_LOG_LEVEL": CHART,
    "DATA_SCIENTIST_PRINCIPAL": CHART,
    "INGEST_SOURCE": CHART,
    "JAVA_OPTS_APPEND": CHART,
    "KEYCLOAK_INTERNAL_URL": CHART,
    "KEYCLOAK_PUBLIC_URL": CHART,
    "POSTGRES_USER": CHART,
    "SPARK_CONF_DIR": CHART,
    "SUPERSET_DB_HOST": CHART,
    "SUPERSET_DB_NAME": CHART,
    "SUPERSET_DB_PORT": CHART,
    "CONFIRM": HOST,
    "LAKEHOUSE_ENV_FILE": HOST,
    "MINIKUBE_HOME": HOST,
    "PROFILE": HOST,
    "SMOKE_AI_OLLAMA": HOST,
    "PORT_OLLAMA": "doctor's probe of the host's Ollama, which is not a port this repo publishes",
    "CUBE_URL": USER,
    "FLIPT": USER,
    "LANGSMITH_PROJECT": USER,
}


def read_by(path: str, text: str) -> set[str]:
    """The variables a Python, JavaScript or shell file reads from its environment or the configuration."""
    if path.endswith(".js"):
        return set(re.findall(r"(?:process\.env|\benv)(?:\.|\[['\"])([A-Z][A-Z0-9_]+)", text))
    if path.endswith(".sh"):
        assigned = set(re.findall(r"(?m)^\s*(?:local |export )?([A-Z][A-Z0-9_]+)=", text))
        return set(re.findall(r"\$\{([A-Z][A-Z0-9_]+)", text)) - assigned
    found = set()
    for node in ast.walk(ast.parse(text)):
        key = None
        if isinstance(node, ast.Subscript) and ENV_LIKE.search(ast.unparse(node.value)):
            key = node.slice
        elif isinstance(node, ast.Call) and node.args:
            func = node.func
            method = isinstance(func, ast.Attribute) and func.attr in ("get", "pop", "setdefault")
            if READER.search(ast.unparse(func)) or (method and ENV_LIKE.search(ast.unparse(func.value))):
                key = node.args[0]
        if isinstance(key, ast.Constant) and isinstance(key.value, str) and NAME.fullmatch(key.value):
            found.add(key.value)
    return found


def test_the_scan_sees_each_way_of_reading():
    code = 'os.environ["A1"]; os.getenv("B1"); env.get("C1"); values["D1"]; _need("E1"); other["NO"]'
    assert read_by("x.py", code) == {"A1", "B1", "C1", "D1", "E1"}
    assert read_by("x.js", 'process.env.A1; env["B1"]') == {"A1", "B1"}
    assert read_by("x.sh", 'B1=1\necho "${A1:?}" "${B1}"') == {"A1"}


def test_every_variable_the_code_reads_is_declared_or_an_explained_exception():
    listed = subprocess.run(
        ["git", "ls-files", "*.py", "*.js", "*.sh"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.split()
    read = {n for f in listed if not f.startswith("tests/") for n in read_by(f, (ROOT / f).read_text())}
    defaults = labconfig.defaults(ROOT)
    declared = {*defaults, *labconfig.read_secrets(ROOT), *derived_env(defaults)}
    assert read - declared == set(EXCEPTIONS), (read - declared) ^ set(EXCEPTIONS)
