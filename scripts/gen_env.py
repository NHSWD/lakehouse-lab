#!/usr/bin/env python3
"""Generate a git-ignored `.env` (mode 0600) from deploy/secrets.toml; never overwrites an existing value (ADR-0003 s4).

`.env` holds secrets: each one declared in deploy/secrets.toml gets a random value of its kind. Ports, settings and
flags are not written; scripts/labconfig.py reads them from deploy/. An existing file only gets the `add_to_existing`
secrets it lacks, and the names of its lines that repeat a default are reported as removable (never removed, no value is
printed).
Usage: gen_env.py [--env PATH]. Exit 0 ok, 2 on usage error. Stdlib only.
"""

from __future__ import annotations

import argparse
import base64
import os
import re
import secrets
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=(.*)$")
HEADER = """\
# Secrets declared in deploy/secrets.toml, with random values (mode 0600, git-ignored; ADR-0003 s4). Ports, settings and
# flags are in deploy/ports.toml and deploy/settings.toml; a line NAME=value here overrides them.
"""


def port_var(name: str, prefix: str = "PORT_") -> str:
    return prefix + name.upper().replace("-", "_")


def read_values(text: str) -> dict[str, str]:
    """Variable -> value of an env file; the last assignment wins, quotes and trailing comments are dropped."""
    out = {}
    for line in text.splitlines():
        m = ASSIGN.match(line)
        if m:
            out[m.group(1)] = m.group(2).split(" #")[0].strip().strip("\"'")
    return out


def load_ports(path: Path) -> dict[str, int]:
    """`PORT_<NAME>` -> port for every `[profiles.*]` entry; of every profile, one `.env` serves every profile."""
    with open(path, "rb") as f:
        data = tomllib.load(f)
    profiles, container = data.get("profiles", {}), data.get("container", {})
    ports = {port_var(name): port for table in profiles.values() for name, port in table.items()}
    ports |= {port_var(name, "CPORT_"): port for name, port in container.items()}
    if not ports or not all(type(p) is int and 1 <= p <= 65535 for p in ports.values()):
        raise ValueError("needs [profiles.*] tables of ports in 1..65535")
    return ports


def expand_ports(value: str, ports: dict[str, int]) -> str:
    """Replace `${CPORT_<NAME>}` with its port; an unknown name is an error, never a literal `${...}` in `.env`."""

    def sub(m: re.Match) -> str:
        if m.group(1) not in ports:
            raise ValueError(f"{m.group(1)} is not a [container] port of ports.toml")
        return str(ports[m.group(1)])

    return re.sub(r"\$\{(CPORT_[A-Z0-9_]+)\}", sub, value)


def assignments(values: dict) -> str:
    return "".join(f"{name}={value}\n" for name, value in values.items())


def random_value(kind: str) -> str:
    """A new value of a `kind` of deploy/secrets.toml (never of `user-supplied`)."""
    if kind == "fernet":
        return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()  # a Fernet key is 32 bytes in base64
    # hex: safe in JDBC URLs, JSON and shell
    if kind == "cookie":
        return secrets.token_hex(16)  # oauth2-proxy needs exactly 16, 24 or 32 bytes: 32 hex characters
    return secrets.token_hex(10 if kind == "id" else 24)  # an S3 access key is 20 characters


def add_missing(env: Path, declared: dict[str, dict]) -> None:
    """Append the `add_to_existing` secrets `env` lacks (or has empty)."""
    text = env.read_text()
    values = read_values(text)
    missing = {
        name: random_value(entry["kind"])
        for name, entry in declared.items()
        if entry["add_to_existing"] and not values.get(name)
    }
    if not missing:
        print(f"{env} exists: left untouched")
        return
    with open(env, "a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + assignments(missing))
    print(f"{env}: added {', '.join(missing)}")


def removable(env: Path, defaults: dict[str, str]) -> list[str]:
    """Names of the lines of `env` that only repeat what deploy/ already says."""
    return [name for name, value in read_values(env.read_text()).items() if defaults.get(name) == value]


def generate(declared: dict[str, dict]) -> str:
    """The text of a new `.env`; a user-supplied secret stays empty."""
    return HEADER + assignments(
        {
            name: "" if entry["kind"] == "user-supplied" else random_value(entry["kind"])
            for name, entry in declared.items()
            if entry["new_env"]
        }
    )


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    a = p.parse_args(argv)
    sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves the script's directory off
    import labconfig  # it imports this module, so not at the top

    try:
        declared = labconfig.read_secrets(ROOT)
    except labconfig.ConfigError as e:
        print(f"gen_env: {e}", file=sys.stderr)
        return 2
    try:
        fd = os.open(a.env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            add_missing(a.env, declared)
            if names := removable(a.env, labconfig.defaults(ROOT)):
                print(f"{a.env}: removable, equal to the default: {', '.join(names)}")
        except (OSError, UnicodeDecodeError, labconfig.ConfigError) as e:
            print(f"gen_env: cannot update {a.env}: {e}", file=sys.stderr)
            return 2
        return 0
    with os.fdopen(fd, "w") as f:
        f.write(generate(declared))
    print(f"{a.env} created (mode 0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
