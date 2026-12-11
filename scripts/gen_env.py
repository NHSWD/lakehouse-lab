#!/usr/bin/env python3
"""Generate a git-ignored `.env` (mode 0600) from `.env.example`; never overwrites an existing file (ADR-0003 s4).

Every variable in the template with an empty value gets a random value; a non-empty template value is kept.
Usage: gen_env.py [--example PATH] [--env PATH]. Exit 0 on created or already present, 2 on usage error. Stdlib only.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")


def generate(example: str) -> str:
    out = []
    for line in example.splitlines():
        m = LINE.match(line)
        if m and not m.group(2).strip():
            name = m.group(1)
            # hex: safe in JDBC URLs, JSON and shell; S3 access key is 20 chars, everything else 32 or 48
            n = 10 if name.endswith(("CLIENT_ID", "ACCESS_KEY")) else 24
            line = f"{name}={secrets.token_hex(n)}"
        out.append(line)
    return "\n".join(out) + "\n"


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--example", type=Path, default=ROOT / ".env.example")
    p.add_argument("--env", type=Path, default=ROOT / ".env")
    a = p.parse_args(argv)
    try:
        text = generate(a.example.read_text())
    except OSError as e:
        print(f"gen_env: cannot read {a.example}: {e}", file=sys.stderr)
        return 2
    try:
        fd = os.open(a.env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        print(f"{a.env} exists: left untouched")
        return 0
    with os.fdopen(fd, "w") as f:
        f.write(text)
    print(f"{a.env} created (mode 0600)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
