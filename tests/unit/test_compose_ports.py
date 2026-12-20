"""Compose host ports come from deploy/ports.toml through `PORT_*` variables (ADR-0002 s5). No Docker needed."""

import re
import tomllib
from pathlib import Path

import pytest

from scripts import doctor, gen_env

ROOT = Path(__file__).resolve().parents[2]
COMPOSE_FILE = ROOT / "deploy" / "compose" / "docker-compose.yml"
COMPOSE = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text()
PORTS_FILE = ROOT / "deploy" / "ports.toml"
with open(PORTS_FILE, "rb") as f:
    PROFILES = tomllib.load(f)["profiles"]

# (service, container port) -> ports.toml entry
PUBLISHED = {
    ("seaweedfs", 9333): "seaweedfs-master",
    ("seaweedfs", 8080): "seaweedfs-volume",
    ("seaweedfs", 8888): "seaweedfs-filer",
    ("seaweedfs", 8333): "seaweedfs-s3",
    ("postgres", 5432): "postgres",
    ("polaris", 8181): "polaris-api",
    ("polaris", 8182): "polaris-mgmt",
    ("trino", 8080): "trino",
    ("trino", 8443): "trino-https",
    ("keycloak", 8080): "keycloak",
    ("oauth2-proxy-dagster", 4180): "oauth2-proxy-dagster",
    ("oauth2-proxy-jupyter", 4180): "oauth2-proxy-jupyter",
    ("openmetadata-server", 8585): "openmetadata",
    ("spark", 4040): "spark-ui",
    ("dagster-webserver", 3000): "dagster",
    ("jupyterlab", 8888): "jupyterlab",
    ("cube", 4000): "cube-api",
    ("superset", 8088): "superset",
    ("prometheus", 9090): "prometheus",
    ("grafana", 3000): "grafana",
    ("chat", 8501): "chat",
}
ENTRY = re.compile(
    r'- "127\.0\.0\.1:\$\{(PORT_[A-Z0-9_]+):\?run make env\}:(\d+|\$\{CPORT_[A-Z0-9_]+:\?run make env\})"'
)
with open(PORTS_FILE, "rb") as f:
    _toml = tomllib.load(f)
CONTAINER = {gen_env.port_var(n, "CPORT_"): p for n, p in _toml["container"].items()}
INTERNAL = set(_toml["container_internal"].values())  # image-internal ports that may stay literal


@pytest.fixture(autouse=True)
def _no_repo_tls(tmp_path, monkeypatch):
    monkeypatch.setattr(gen_env, "TLS_DIR", tmp_path / "tls")


def published() -> dict[tuple[str, int], str]:
    """(service, container port) -> variable; every item of every `ports:` block must have the variable form."""
    services = COMPOSE.split("\nservices:\n", 1)[1].split("\nvolumes:\n", 1)[0]
    parts = re.split(r"^  ([a-z][a-z0-9-]*):\n", services, flags=re.M)
    out = {}
    for name, body in zip(parts[1::2], parts[2::2], strict=True):
        assert "network_mode" not in body, name
        for block in re.findall(r"^    ports:(.*\n(?:      .*\n)*)", body + "\n", flags=re.M):
            head, *items = block.rstrip().split("\n")
            assert not head.strip() and items, f"{name}: use a block list"
            for item in items:
                m = ENTRY.fullmatch(item.strip())
                assert m, f"{name}: host port must be a PORT_ variable on 127.0.0.1: {item.strip()}"
                cport = m.group(2)
                if cport.startswith("$"):  # container side from ports.toml [container]
                    cport = CONTAINER[cport.split("{")[1].split(":")[0]]
                out[name, int(cport)] = m.group(1)
    return out


def test_every_published_port_uses_the_variable_of_its_ports_toml_entry():
    assert published() == {key: gen_env.port_var(name) for key, name in PUBLISHED.items()}


def test_generated_env_resolves_compose_host_ports_to_ports_toml(tmp_path):
    env = tmp_path / ".env"
    assert gen_env.main(["--env", str(env)]) == 0
    values = gen_env.read_values(env.read_text())
    ports = {name: port for table in PROFILES.values() for name, port in table.items()}
    resolved = {key: int(values[var]) for key, var in published().items()}
    assert resolved == {key: ports[name] for key, name in PUBLISHED.items()}


def test_existing_env_gets_only_the_missing_port_variables(tmp_path, capsys):
    env = tmp_path / ".env"
    old = "POSTGRES_PASSWORD=keep\nPORT_TRINO=18090\nPORT_POSTGRES="  # no trailing newline
    env.write_text(old)
    env.chmod(0o600)
    assert gen_env.main(["--env", str(env)]) == 0
    text = env.read_text()
    assert text.startswith(old + "\n")
    values = gen_env.read_values(text)
    assert values["POSTGRES_PASSWORD"] == "keep" and values["PORT_TRINO"] == "18090"
    assert values["PORT_POSTGRES"] == str(PROFILES["core"]["postgres"])
    assert set(gen_env.load_ports(PORTS_FILE)) <= set(values)
    assert env.stat().st_mode & 0o777 == 0o600
    assert "PORT_TRINO=18090 kept" in capsys.readouterr().out
    assert gen_env.main(["--env", str(env)]) == 0
    assert env.read_text() == text


@pytest.mark.parametrize("toml", ["", "[profiles.core]\ntrino = 70000\n", '[profiles.core]\ntrino = "1"\n', "x ="])
def test_bad_ports_file_is_a_usage_error_and_writes_nothing(tmp_path, toml):
    ports, env = tmp_path / "ports.toml", tmp_path / ".env"
    ports.write_text(toml)
    assert gen_env.main(["--env", str(env), "--ports-file", str(ports)]) == 2
    assert not env.exists()


def test_doctor_probes_the_ports_set_in_the_env_file(tmp_path):
    env = tmp_path / ".env"
    ports = {"trino": 8090, "postgres": 5432}
    assert doctor.apply_overrides(ports, env) == ports  # no file
    env.write_text('export PORT_TRINO="18090" # local\nPORT_POSTGRES=\n')
    assert doctor.apply_overrides(ports, env) == {"trino": 18090, "postgres": 5432}
    for bad in ("0", "70000", "abc"):
        env.write_text(f"PORT_TRINO={bad}\n")
        with pytest.raises(doctor.UsageError, match="PORT_TRINO"):
            doctor.apply_overrides(ports, env)


@pytest.mark.parametrize("script", ["smoke_core.sh", "smoke_etl.sh", "smoke_governance.sh"])
def test_smoke_scripts_have_no_literal_host_port(script):
    assert not re.search(r"127\.0\.0\.1:\d", (ROOT / "scripts" / script).read_text())


def test_governance_container_ports_come_from_ports_toml():
    lines = COMPOSE.split("# ---- governance profile", 1)[1].splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    for literal in ("keycloak:8080", "dagster-webserver:3000", "jupyterlab:8888", "4180"):
        assert literal not in code, literal
    cfg = "".join(f.read_text() for f in (ROOT / "deploy" / "config" / "trino").glob("config.*.properties"))
    assert not re.search(r"(port=|:)\d{4}", cfg)


PORT_LIKE = re.compile(r"(?<![\w.])[1-9]\d{3,4}(?![\w.])")
CONFIGS = [
    *(ROOT / "deploy" / "config").glob("*/*.sh"),
    *(ROOT / "deploy" / "images").glob("*/*.sh"),
    *(ROOT / "deploy" / "config" / "trino").glob("config.*.properties"),
    ROOT / "deploy" / "config" / "dagster" / "dagster.yaml",
]


def _literal_ports(text: str) -> set[int]:
    code = "\n".join(line.split(" #")[0] for line in text.splitlines() if not line.lstrip().startswith("#"))
    return {int(m) for m in PORT_LIKE.findall(code)}


def test_no_literal_core_container_port_in_compose_or_configs():
    """Container ports come from `${CPORT_*}` (ports.toml [container]); only [container_internal] may stay literal."""
    allowed = INTERNAL | {65536}  # 65536: the nofile ulimit
    assert _literal_ports(COMPOSE) <= allowed, sorted(_literal_ports(COMPOSE) - allowed)
    for f in CONFIGS:
        assert _literal_ports(f.read_text()) <= allowed, f
    assert "--port" not in (ROOT / "deploy" / "images" / "jupyter" / "Dockerfile").read_text()  # Compose passes it
    assert _literal_ports((ROOT / "deploy" / "config" / "seaweedfs" / "entrypoint.sh").read_text()) <= allowed
    for script in ("smoke_core.sh", "smoke_etl.sh", "smoke_governance.sh"):
        assert not re.search(r"dc port \S+ \d", (ROOT / "scripts" / script).read_text()), script


def test_dagster_workspace_port_matches_the_grpc_container_port():
    """workspace.yaml cannot read the environment, so its literal must equal [container] dagster-grpc."""
    ws = (ROOT / "deploy" / "config" / "dagster" / "workspace.yaml").read_text()
    assert re.search(r"^\s+port: (\d+)$", ws, re.M).group(1) == str(CONTAINER["CPORT_DAGSTER_GRPC"])


def test_template_defaults_expand_to_ports_toml_and_unknown_names_fail(tmp_path):
    env = tmp_path / ".env"
    assert gen_env.main(["--env", str(env)]) == 0
    values = gen_env.read_values(env.read_text())
    assert values["S3_ENDPOINT"] == f"http://seaweedfs-s3:{CONTAINER['CPORT_SEAWEEDFS_S3']}"
    assert values["TRINO_PORT"] == str(CONTAINER["CPORT_TRINO"])
    assert all("${" not in v for v in values.values())
    bad = tmp_path / "example"
    bad.write_text("X=${CPORT_NOPE}\n")
    assert gen_env.main(["--example", str(bad), "--env", str(tmp_path / "e2")]) == 2


# ---- Trino auth modes (#158): open mode is local-dev only, so it must fail closed and stay on loopback

TRINO_AUTH_MODES = ("none", "oauth2")


def test_trino_auth_has_no_default_and_open_mode_is_loopback_only():
    assert "${TRINO_AUTH:-" not in COMPOSE  # unset must not silently mean open mode
    trino = COMPOSE.split("\n  trino:\n", 1)[1].split("\n  spark:", 1)[0]
    block = trino.split("    ports:\n", 1)[1].split("\n    depends_on", 1)[0]
    ports = re.findall(r'^\s+- "([^"]+)"$', block, flags=re.M)
    assert len(ports) == 2 and all(p.startswith("127.0.0.1:") for p in ports)  # both modes share these bindings
    for mode in TRINO_AUTH_MODES:  # the files each mode mounts exist
        for kind in ("config", "access-control"):
            assert (ROOT / "deploy" / "config" / "trino" / f"{kind}.{mode}.properties").is_file()


def _compose_ok():
    import subprocess

    try:
        return subprocess.run(["docker", "compose", "version"], capture_output=True).returncode == 0
    except FileNotFoundError:
        return False


def _render(env_file: Path, auth: str | None):
    import os
    import subprocess

    env = {k: v for k, v in os.environ.items() if k != "TRINO_AUTH"}
    env["COMPOSE_ENV_FILES"] = str(env_file)
    if auth:
        env["TRINO_AUTH"] = auth
    return subprocess.run(
        ["docker", "compose", "-f", str(COMPOSE_FILE), "--profile", "*", "config", "--format", "json"],
        capture_output=True,
        text=True,
        env=env,
    )


@pytest.mark.skipif(not _compose_ok(), reason="needs docker compose")
def test_rendered_compose_fails_closed_and_binds_loopback(tmp_path):
    import json

    env_file = tmp_path / ".env"
    assert gen_env.main(["--env", str(env_file)]) == 0
    r = _render(env_file, None)
    assert r.returncode != 0 and "TRINO_AUTH must be none or oauth2" in r.stderr
    for mode in TRINO_AUTH_MODES:
        r = _render(env_file, mode)
        assert r.returncode == 0, r.stderr
        for p in json.loads(r.stdout)["services"]["trino"]["ports"]:
            assert p["host_ip"] == "127.0.0.1", (mode, p)
