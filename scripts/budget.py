#!/usr/bin/env python3
"""`make up` RAM budget guard (ADR-0002): sum `mem_limit` of the selected services and refuse above the limit.

Reads the rendered Compose config (`docker compose config --format json`) through an injectable runner, so unit tests
need no Docker. The budget table lives in deploy/budgets.toml (ADR-0002). Stdlib only.

Subcommands:
  check --profiles a,b   guard one selection (core is always added); exit 0 ok, 1 refused, 2 usage error
  normalize --profiles   print the normalised profile list (comma separated, core first) for the Makefile
  smoke                  run the guard on every documented combination in deploy/budgets.toml, then validate every
                         service of every profile (`--profile '*'`) so a misspelled profile is caught
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BUDGETS = ROOT / "deploy" / "budgets.toml"
DEFAULT_COMPOSE = ROOT / "deploy" / "compose" / "docker-compose.yml"
ALWAYS = "core"
GIB = 2**30
TIMEOUT = 60
NAME_RE = re.compile(r"[a-z][a-z0-9-]*")
UNITS = {"": 1, "b": 1, "k": 2**10, "kb": 2**10, "m": 2**20, "mb": 2**20, "g": 2**30, "gb": 2**30}

# runner(argv, timeout) -> (returncode, stdout, stderr); may raise FileNotFoundError / subprocess.TimeoutExpired
Runner = Callable[[Sequence[str], int], tuple[int, str, str]]


class UsageError(Exception):
    pass


@dataclass(frozen=True)
class Table:
    limit_gib: float
    profiles: dict[str, float]  # per-profile budget in GiB, in ADR order
    combinations: list[tuple[str, list[str]]] = field(default_factory=list)


@dataclass
class Report:
    profiles: list[str]
    per_service: dict[str, tuple[str, int, int]]  # service -> (profile, mem_limit bytes, replicas)
    errors: list[str]
    limit_bytes: int
    table: Table

    @property
    def per_profile(self) -> dict[str, int]:
        out = dict.fromkeys(self.profiles, 0)
        for prof, b, n in self.per_service.values():
            out[prof] = out.get(prof, 0) + b * n
        return out

    @property
    def total(self) -> int:
        return sum(b * n for _, b, n in self.per_service.values())

    @property
    def ok(self) -> bool:
        return not self.errors and self.total <= self.limit_bytes


def subprocess_runner(argv: Sequence[str], timeout: int) -> tuple[int, str, str]:
    p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, p.stdout, p.stderr


def load_table(path: Path = DEFAULT_BUDGETS) -> Table:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise UsageError(f"cannot read budget table {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise UsageError(f"invalid budget table {path}: {e}") from e
    try:
        limit = float(data["budget"]["limit_gib"])
        profiles = {str(k): float(v) for k, v in data["profiles"].items()}
        combos = [(str(c["name"]), [str(p) for p in c["profiles"]]) for c in data.get("combination", [])]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise UsageError(f"malformed budget table {path}: {e!r}") from e
    if ALWAYS not in profiles:
        raise UsageError(f"budget table {path} has no {ALWAYS!r} profile")
    return Table(limit, profiles, combos)


def parse_profiles(raw: str, table: Table) -> list[str]:
    """Split on commas/whitespace, validate against the table, add core, dedupe, order as in the table."""
    names = [n for n in re.split(r"[,\s]+", raw.strip()) if n]
    for n in names:
        if not NAME_RE.fullmatch(n):
            raise UsageError(f"invalid profile name {n!r} (allowed: lowercase letters, digits, dash)")
        if n not in table.profiles:
            raise UsageError(f"unknown profile {n!r}; available: {', '.join(table.profiles)}")
    wanted = {ALWAYS, *names}
    return [p for p in table.profiles if p in wanted]


def parse_mem(value: object) -> int | None:
    """Compose `mem_limit` -> bytes. Accepts int, numeric string or docker units (2g). None if absent/invalid/<=0."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        n = int(value)
    elif isinstance(value, str):
        m = re.fullmatch(r"\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*", value)
        if not m or m.group(2).lower() not in UNITS:
            return None
        n = int(float(m.group(1)) * UNITS[m.group(2).lower()])
    else:
        return None
    return n if n > 0 else None


def render_config(profiles: Sequence[str], compose_file: Path, runner: Runner) -> dict:
    argv = ["docker", "compose", "-f", str(compose_file)]
    for p in profiles:
        argv += ["--profile", p]
    argv += ["config", "--format", "json"]
    try:
        rc, out, err = runner(argv, TIMEOUT)
    except FileNotFoundError as e:
        raise UsageError("docker CLI not found on PATH") from e
    except subprocess.TimeoutExpired as e:
        raise UsageError(f"docker compose config timed out after {TIMEOUT}s") from e
    if rc != 0:
        raise UsageError(f"docker compose config failed: {err.strip() or f'exit {rc}'}")
    try:
        cfg = json.loads(out)
    except json.JSONDecodeError as e:
        raise UsageError("docker compose config printed non-JSON output") from e
    if not isinstance(cfg, dict):
        raise UsageError("docker compose config printed unexpected JSON")
    return cfg


def effective_replicas(svc: dict) -> int | None:
    """Replica count as rendered by compose: `scale`, else `deploy.replicas`, else 1. None if invalid."""
    deploy = svc.get("deploy")
    raw = svc.get("scale")
    if raw is None:
        raw = deploy.get("replicas") if isinstance(deploy, dict) else None
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return None
    return raw


def evaluate(config: dict, profiles: list[str], table: Table) -> Report:
    """Pure: sum mem_limit of the services in the rendered config. Every refusal reason goes into `errors`."""
    services = config.get("services") or {}
    report = Report(profiles, {}, [], round(table.limit_gib * GIB), table)
    if not isinstance(services, dict):
        report.errors.append("rendered config has no services mapping")
        return report
    if not services:
        report.errors.append("rendered config contains no services for the selected profiles")
    for name in sorted(services):
        svc = services[name] if isinstance(services[name], dict) else {}
        svc_profiles = svc.get("profiles") or []
        if len(svc_profiles) != 1:  # ADR-0002 s2: a service lives in exactly one profile, none are profile-less
            report.errors.append(f"service {name!r} must be in exactly one profile (has {svc_profiles or 'none'})")
            continue
        mem = parse_mem(svc.get("mem_limit"))
        if mem is None:
            report.errors.append(f"service {name!r} has no valid mem_limit (ADR-0002 s3)")
            continue
        replicas = effective_replicas(svc)
        if replicas is None:
            report.errors.append(f"service {name!r} has an invalid scale/deploy.replicas")
            continue
        if svc_profiles[0] not in table.profiles:
            report.errors.append(f"service {name!r} is in unknown profile {svc_profiles[0]!r} (ADR-0002 s2)")
            continue
        report.per_service[name] = (svc_profiles[0], mem, replicas)
    return report


def _gib(b: int) -> str:
    if 0 < b < GIB * 0.005:  # would round to 0
        return "<0.01"
    return f"{b / GIB:.2f}".rstrip("0").rstrip(".")


def render_report(r: Report) -> str:
    lines = [f"RAM budget for profiles: {', '.join(r.profiles)}"]
    for prof, b in r.per_profile.items():
        budget = r.table.profiles.get(prof)
        note = f" (profile budget {budget:g}, over)" if budget is not None and b > budget * GIB else ""
        lines.append(f"  {prof:<12} {_gib(b):>6} GiB{note}")
        for name, (p, sb, n) in r.per_service.items():
            if p == prof:
                times = f" ({_gib(sb)} GiB x {n} replicas)" if n != 1 else ""
                lines.append(f"    {name:<24} {_gib(sb * n):>6} GiB{times}")
    lines.append(f"  total        {_gib(r.total)} GiB of {_gib(r.limit_bytes)} GiB")
    for e in r.errors:
        lines.append(f"  refused: {e}")
    if r.total > r.limit_bytes:
        lines.append(f"  refused: {_gib(r.total - r.limit_bytes)} GiB over budget; drop a profile (ADR-0002)")
    return "\n".join(lines)


def check(raw_profiles: str, table: Table, compose_file: Path, runner: Runner) -> Report:
    profiles = parse_profiles(raw_profiles, table)
    if not compose_file.is_file():
        raise UsageError(f"compose file not found: {compose_file}")
    return evaluate(render_config(profiles, compose_file, runner), profiles, table)


def check_all_profiles(table: Table, compose_file: Path, runner: Runner) -> Report:
    """Validate every service of every profile (`--profile '*'`). The total is not budgeted."""
    if not compose_file.is_file():
        raise UsageError(f"compose file not found: {compose_file}")
    return evaluate(render_config(["*"], compose_file, runner), list(table.profiles), table)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="budget", description="RAM budget guard for Compose profiles (ADR-0002).")
    p.add_argument("--budgets-file", type=Path, default=DEFAULT_BUDGETS)
    p.add_argument("--compose-file", type=Path, default=DEFAULT_COMPOSE)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("check", "normalize"):
        s = sub.add_parser(name)
        s.add_argument("--profiles", default="", help="comma or space separated; core is always included")
    sub.add_parser("smoke")
    return p


def main(argv: Sequence[str] | None = None, runner: Runner = subprocess_runner) -> int:
    args = build_parser().parse_args(argv)  # argparse exits 2 on usage errors
    try:
        table = load_table(args.budgets_file)
        if args.cmd == "normalize":
            print(",".join(parse_profiles(args.profiles, table)))
            return 0
        if args.cmd == "check":
            report = check(args.profiles, table, args.compose_file, runner)
            print(render_report(report), file=sys.stdout if report.ok else sys.stderr)
            return 0 if report.ok else 1
        failed = 0
        for name, profs in table.combinations:
            report = check(",".join(profs), table, args.compose_file, runner)
            print(f"[{'ok' if report.ok else 'FAIL'}] {name}: {_gib(report.total)} GiB ({'+'.join(report.profiles)})")
            if not report.ok:
                print(render_report(report), file=sys.stderr)
                failed += 1
        if not table.combinations:
            raise UsageError("no documented combinations in the budget table")
        everything = check_all_profiles(table, args.compose_file, runner)
        print(
            f"[{'ok' if not everything.errors else 'FAIL'}] all profiles: {len(everything.per_service)} services valid"
        )
        if everything.errors:
            print(render_report(everything), file=sys.stderr)
            failed += 1
        return 1 if failed else 0
    except UsageError as e:
        print(f"budget: error: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
