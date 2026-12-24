"""Records docs/walkthrough/demo.cast with asciinema: `make up`, `make smoke`, then tests/e2e/walkthrough_demo.py.

Needs asciinema (`brew install asciinema`), `make deps`, the stack lock, and no running `make forward`.
    uv run python -m tests.e2e.walkthrough_cast
`make up` installs or updates the cluster from this checkout. Every output line is redacted before asciinema sees it
(tests/e2e/walkthrough_redact.py), and the finished cast is scanned again. Exit 1 = a command failed or a secret shows.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

from scripts import gen_env
from tests.e2e import demo_m2, walkthrough_redact

ROOT = Path(__file__).resolve().parents[2]
CAST = ROOT / "docs" / "walkthrough" / "demo.cast"
RAW = ROOT / "build" / "walkthrough" / "demo.cast"
PROFILES = "etl,bi,ai,obs"  # core and governance are always installed
IDLE_LIMIT = 2
COMMANDS = (
    f"make up PROFILES={PROFILES}",
    f"make smoke PROFILES={PROFILES}",
    "uv run python -m tests.e2e.walkthrough_demo",
)


def secrets() -> list[str]:
    path = demo_m2.env_path()
    return walkthrough_redact.secret_values(gen_env.read_values(path.read_text())) if path.exists() else []


def session() -> int:
    """What asciinema records: each command after a prompt, its output line by line."""
    env = os.environ | {"PYTHONUNBUFFERED": "1"}
    for command in COMMANDS:
        print(f"$ {command}", flush=True)
        p = subprocess.Popen(
            command.split(), cwd=ROOT, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, errors="replace"
        )
        for line in p.stdout:
            # read again: a first `make up` writes the env file
            print(walkthrough_redact.redact(line, secrets()), end="", flush=True)
        if p.wait():
            print(f"{command}: exit {p.returncode}", flush=True)
            return p.returncode
    return 0


def output_of(cast: str) -> str:
    events = (json.loads(line) for line in cast.splitlines()[1:] if line.startswith("["))
    return "".join(data for _, kind, data in events if kind == "o")


def record() -> int:
    if not shutil.which("asciinema"):
        print("asciinema is not installed: brew install asciinema", file=sys.stderr)
        return 1
    RAW.parent.mkdir(parents=True, exist_ok=True)
    code = subprocess.run(
        ["asciinema", "record", "--headless", "--return", "--overwrite", "--output-format", "asciicast-v2"]
        + ["--idle-time-limit", str(IDLE_LIMIT), "--window-size", "120x30", "--title", "lakehouse-lab walkthrough"]
        + ["--command", "uv run python -m tests.e2e.walkthrough_cast --session", str(RAW)],
        cwd=ROOT,
        check=False,
    ).returncode
    if code:
        print(f"recording failed (exit {code}), see {RAW}", file=sys.stderr)
        return 1
    cast = RAW.read_text()
    text = output_of(cast)
    if found := walkthrough_redact.leaks(cast, secrets()) + walkthrough_redact.leaks(text, secrets()):
        print(f"{found} secret(s) in the recording, {CAST} left as it was", file=sys.stderr)
        return 1
    if str(Path.home()) in cast:
        print(f"a home directory path is in the recording, {CAST} left as it was", file=sys.stderr)
        return 1
    CAST.parent.mkdir(parents=True, exist_ok=True)
    CAST.write_text(cast)
    print(f"ok: {CAST.relative_to(ROOT)}, {len(text.splitlines())} lines, {len(secrets())} secrets checked")
    return 0


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Record the walkthrough cast.")
    p.add_argument("--session", action="store_true", help=argparse.SUPPRESS)
    return session() if p.parse_args(argv).session else record()


if __name__ == "__main__":
    sys.exit(main())
