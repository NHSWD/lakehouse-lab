"""Compose host ports come from deploy/ports.toml through `PORT_*` variables (ADR-0002 s5). No Docker needed."""

import re
import tomllib
from pathlib import Path

import pytest

from scripts import doctor, gen_env

ROOT = Path(__file__).resolve().parents[2]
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
}
ENTRY = re.compile(
    r'- "127\.0\.0\.1:\$\{(PORT_[A-Z0-9_]+):\?run make env\}:(\d+|\$\{CPORT_[A-Z0-9_]+:\?run make env\})"'
)
with open(PORTS_FILE, "rb") as f:
    CONTAINER = {gen_env.port_var(n, "CPORT_"): p for n, p in tomllib.load(f)["container"].items()}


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
    cfg = "".join(f.read_text() for f in (ROOT / "deploy" / "compose" / "trino").glob("config.*.properties"))
    assert not re.search(r"(port=|:)\d{4}", cfg)
