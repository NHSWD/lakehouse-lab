#!/usr/bin/env python3
"""Generate a git-ignored `.env` (mode 0600) from `.env.example`; never overwrites an existing value (ADR-0003 s4).

Every variable in the template with an empty value gets a random value; a non-empty template value is kept.
Each host port in deploy/ports.toml becomes `PORT_<NAME>`. An existing file only gets the port variables
and LATE_SECRETS it lacks.
Usage: gen_env.py [--example PATH] [--env PATH] [--ports-file PATH]. Exit 0 ok, 2 on usage error. Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
ASSIGN = re.compile(r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*)\s*=(.*)$")
# Secrets no data volume was initialised with, so generating them into an existing .env cannot break a stack.
LATE_SECRETS = ("JUPYTER_TOKEN",)


def port_var(name: str) -> str:
    return "PORT_" + name.upper().replace("-", "_")


def read_values(text: str) -> dict[str, str]:
    """Variable -> value of an env file; the last assignment wins, quotes and trailing comments are dropped."""
    out = {}
    for line in text.splitlines():
        m = ASSIGN.match(line)
        if m:
            out[m.group(1)] = m.group(2).split(" #")[0].strip().strip("\"'")
    return out


def load_ports(path: Path) -> dict[str, int]:
    """`PORT_<NAME>` -> port for every `[profiles.*]` entry; of every profile, as Compose interpolates all services."""
    with open(path, "rb") as f:
        profiles = tomllib.load(f).get("profiles", {})
    ports = {port_var(name): port for table in profiles.values() for name, port in table.items()}
    if not ports or not all(type(p) is int and 1 <= p <= 65535 for p in ports.values()):
        raise ValueError("needs [profiles.*] tables of ports in 1..65535")
    return ports


def assignments(values: dict) -> str:
    return "".join(f"{name}={value}\n" for name, value in values.items())


def random_value(name: str) -> str:
    # hex: safe in JDBC URLs, JSON and shell; S3 access key is 20 chars, everything else 32 or 48
    return secrets.token_hex(10 if name.endswith(("CLIENT_ID", "ACCESS_KEY")) else 24)


def add_missing(env: Path, ports: dict[str, int]) -> None:
    """Append the port variables and late secrets `env` lacks (or has empty); report changed ports."""
    text = env.read_text()
    values = read_values(text)
    missing = {name: str(port) for name, port in ports.items() if not values.get(name)}
    missing |= {name: random_value(name) for name in LATE_SECRETS if not values.get(name)}
    for name, port in ports.items():
        if name not in missing and values[name] != str(port):
            print(f"{env}: {name}={values[name]} kept (ports.toml: {port})")
    if not missing:
        print(f"{env} exists: left untouched")
        return
    with open(env, "a") as f:
        f.write(("" if not text or text.endswith("\n") else "\n") + assignments(missing))
    print(f"{env}: added {', '.join(missing)}")


def generate(example: str) -> str:
    out = []
    for line in example.splitlines():
        m = LINE.match(line)
        if m and not m.group(2).strip():
            line = f"{m.group(1)}={random_value(m.group(1))}"
        out.append(line)
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--example", type=Path, default=ROOT / ".env.example")
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    p.add_argument("--ports-file", type=Path, default=ROOT / "deploy" / "ports.toml")
    a = p.parse_args(argv)
    try:
        ports = load_ports(a.ports_file)
    except (OSError, ValueError) as e:
        print(f"gen_env: cannot use {a.ports_file}: {e}", file=sys.stderr)
        return 2
    try:
        text = generate(a.example.read_text())
    except OSError as e:
        print(f"gen_env: cannot read {a.example}: {e}", file=sys.stderr)
        return 2
    try:
        fd = os.open(a.env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        try:
            add_missing(a.env, ports)
        except (OSError, UnicodeDecodeError) as e:
            print(f"gen_env: cannot update {a.env}: {e}", file=sys.stderr)
            return 2
        return 0
    with os.fdopen(fd, "w") as f:
        f.write(text + assignments(ports))
    print(f"{a.env} created (mode 0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
