#!/usr/bin/env python3
"""`make doctor`: preflight checks for Docker, RAM, CPU architecture and host ports (stdlib only).

Every check is a pure function of injected inputs (subprocess runner, socket factory, platform info),
so unit tests need no Docker. See docs/research/0001-make-doctor.md.

Ports are those of deploy/ports.toml, replaced by any `PORT_<NAME>` set in the env file or the shell
(the shell wins, as in Docker Compose).

Exit codes: 0 no FAIL (WARN allowed unless --strict), 1 any FAIL (or WARN with --strict), 2 usage/internal error.
"""

from __future__ import annotations

import argparse
import errno
import importlib.util
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import tomllib
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path

PASS, WARN, FAIL = "PASS", "WARN", "FAIL"

# Thresholds (GiB of the Docker VM's MemTotal), final per ADR-0002 (docs/adr/0002-ram-budget-and-compose-profiles.md).
RAM_PASS_MIN_GIB = 25  # ADR-0002 amendment 2026-12-16: a 26 GiB VM reports about 25.4
RAM_PASS_MAX_GIB = 27
RAM_FAIL_BELOW_GIB = 12
# The Kubernetes size, `[k8s] vm_gib` of deploy/budgets.toml (ADR-0010 s7): a 22 GiB VM reports about 21.5.
RAM_K8S_MIN_GIB = 21
RAM_K8S_MAX_GIB = 22.5
HOST_RAM_MIN_GIB = 31  # a "32 GB" Mac reports slightly less

COMPOSE_PROJECT = "lakehouse"  # `name:` in deploy/compose/docker-compose.yml
DEFAULT_PROFILE = "core"
ROOT = Path(__file__).resolve().parent.parent
DEFAULT_PORTS_FILE = ROOT / "deploy" / "ports.toml"
# loaded by path: `python3 -I scripts/doctor.py` has no import path to the sibling script
_spec = importlib.util.spec_from_file_location("gen_env", Path(__file__).with_name("gen_env.py"))
gen_env = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(gen_env)
GIB = 2**30
TIMEOUT = 15


@dataclass(frozen=True)
class Result:
    id: str
    status: str
    message: str
    fix: str = ""


@dataclass(frozen=True)
class PlatformInfo:
    system: str  # platform.system(), e.g. "Darwin"
    machine: str  # platform.machine() of the running Python
    translated: bool = False  # Python runs under Rosetta
    hw_arm64: bool | None = None  # real hardware is Apple Silicon (None = unknown)
    mem_bytes: int | None = None  # host RAM


# runner(argv, timeout) -> (returncode, stdout, stderr); may raise FileNotFoundError / subprocess.TimeoutExpired
Runner = Callable[[Sequence[str], int], tuple[int, str, str]]


def subprocess_runner(argv: Sequence[str], timeout: int) -> tuple[int, str, str]:
    p = subprocess.run(list(argv), capture_output=True, text=True, timeout=timeout, check=False)
    return p.returncode, p.stdout, p.stderr


def normalize_arch(value: str) -> str:
    v = (value or "").strip().lower()
    return {"aarch64": "arm64", "arm64": "arm64", "x86_64": "x86_64", "amd64": "x86_64"}.get(v, v)


# ---------------------------------------------------------------- docker


@dataclass(frozen=True)
class DockerInfo:
    ok: bool
    kind: str = ""  # when not ok: cli-missing | permission-denied | unreachable | timeout | bad-output
    detail: str = ""
    data: dict | None = None


def read_docker_info(runner: Runner, which: Callable[[str], str | None] = shutil.which) -> DockerInfo:
    """Run `docker info` once. The return code is checked first: on failure the CLI still prints zeroed JSON."""
    if which("docker") is None:
        return DockerInfo(False, "cli-missing")
    try:
        rc, out, err = runner(["docker", "info", "--format", "{{json .}}"], TIMEOUT)
    except FileNotFoundError:
        return DockerInfo(False, "cli-missing")
    except subprocess.TimeoutExpired:
        return DockerInfo(False, "timeout", f"docker info did not answer within {TIMEOUT}s")
    if rc != 0:
        low = err.lower()
        detail = err.strip() or f"docker info exited {rc}"
        if "permission denied" in low:
            return DockerInfo(False, "permission-denied", detail)
        return DockerInfo(False, "unreachable", detail)
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return DockerInfo(False, "bad-output", "docker info printed non-JSON output")
    if not isinstance(data, dict):
        return DockerInfo(False, "bad-output", "docker info printed unexpected JSON")
    if data.get("ServerErrors"):
        return DockerInfo(False, "unreachable", "; ".join(str(e) for e in data["ServerErrors"]))
    return DockerInfo(True, data=data)


def check_docker_cli(info: DockerInfo) -> Result:
    if info.kind == "cli-missing":
        return Result(
            "docker_cli",
            FAIL,
            "docker CLI not found on PATH",
            "install Docker Desktop (https://docs.docker.com/desktop/)",
        )
    return Result("docker_cli", PASS, "docker CLI found")


def check_docker_daemon(info: DockerInfo) -> Result:
    if info.kind == "cli-missing":
        return Result("docker_daemon", FAIL, "cannot reach daemon: docker CLI missing", "install Docker Desktop first")
    if info.kind == "permission-denied":
        return Result(
            "docker_daemon",
            FAIL,
            f"permission denied talking to the docker daemon: {info.detail}",
            "add your user to the docker group or fix the socket permissions, then re-login",
        )
    if info.kind == "timeout":
        return Result("docker_daemon", FAIL, info.detail, "restart Docker Desktop; the daemon is hung")
    if info.kind in ("unreachable", "bad-output"):
        return Result(
            "docker_daemon",
            FAIL,
            f"docker daemon unreachable: {info.detail}",
            "start Docker Desktop and wait until it reports running",
        )
    d = info.data or {}
    ctx = (d.get("ClientInfo") or {}).get("Context", "?")
    return Result("docker_daemon", PASS, f"docker daemon reachable ({d.get('ServerVersion', '?')}, ctx {ctx})")


def check_compose(runner: Runner, info: DockerInfo) -> Result:
    if not info.ok:
        return Result(
            "docker_compose", FAIL, "cannot check compose: docker unavailable", "fix the docker checks above first"
        )
    try:
        rc, out, err = runner(["docker", "compose", "version", "--short"], TIMEOUT)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return Result("docker_compose", FAIL, f"docker compose not usable: {e}", "install the Docker Compose v2 plugin")
    version = out.strip().lstrip("v")
    if rc != 0 or not version:
        return Result(
            "docker_compose", FAIL, f"docker compose v2 missing: {err.strip()}", "install the Docker Compose v2 plugin"
        )
    try:
        major = int(version.split(".")[0])
    except ValueError:
        return Result(
            "docker_compose",
            WARN,
            f"unrecognised compose version {version!r}",
            "ensure Docker Compose v2+ is installed",
        )
    if major < 2:
        return Result(
            "docker_compose", FAIL, f"docker compose {version} is too old (need v2+)", "upgrade Docker Desktop"
        )
    return Result("docker_compose", PASS, f"docker compose {version}")


def check_kustomize(runner: Runner) -> Result:
    """Kustomize renders the optional post-render overlays of the K8s charts (ADR-0010 s3); only the minikube
    targets need it."""
    fix = "brew install kustomize"
    try:
        rc, out, _ = runner(["kustomize", "version"], TIMEOUT)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return Result("kustomize", WARN, "kustomize not found (needed by make up and the chart CI job)", fix)
    if rc != 0 or not out.strip():
        return Result("kustomize", WARN, "kustomize is installed but `kustomize version` failed", fix)
    return Result("kustomize", PASS, f"kustomize {out.strip().splitlines()[0]}")


# ---------------------------------------------------------------- arch


def gather_platform(runner: Runner) -> PlatformInfo:
    system, machine = platform.system(), platform.machine()
    translated, hw_arm64, mem = False, None, None
    if system == "Darwin":

        def sysctl(key: str) -> str | None:
            try:
                rc, out, _ = runner(["sysctl", "-n", key], 5)
            except (FileNotFoundError, subprocess.TimeoutExpired):
                return None
            return out.strip() if rc == 0 else None

        translated = sysctl("sysctl.proc_translated") == "1"
        hw = sysctl("hw.optional.arm64")
        hw_arm64 = None if hw is None else hw == "1"
        raw = sysctl("hw.memsize")
        mem = int(raw) if raw and raw.isdigit() else None
    return PlatformInfo(system, machine, translated, hw_arm64, mem)


def check_arch(plat: PlatformInfo, info: DockerInfo) -> Result:
    host = normalize_arch(plat.machine)
    host_is_arm = plat.hw_arm64 is True or (plat.hw_arm64 is None and host == "arm64")
    if not host_is_arm:
        return Result(
            "arch",
            WARN,
            f"host is {host or 'unknown'}, not arm64; the project is arm64-first",
            "unsupported target: expect slow or failing images",
        )
    if plat.translated or host != "arm64":
        return Result(
            "arch",
            FAIL,
            "Python runs under Rosetta (x86_64) on an arm64 host",
            "install a native arm64 Python and re-run",
        )
    if not info.ok:
        return Result(
            "arch", FAIL, "host is arm64 but the Docker daemon arch is unknown", "fix the docker daemon check first"
        )
    daemon = normalize_arch((info.data or {}).get("Architecture", ""))
    if daemon != "arm64":
        return Result(
            "arch",
            FAIL,
            f"host is arm64 but the Docker daemon is {daemon or 'unknown'} (Rosetta/Intel emulation)",
            "use the Apple Silicon build of Docker Desktop and disable x86_64 emulation for the VM",
        )
    return Result("arch", PASS, "host arm64, Docker daemon arm64")


# ---------------------------------------------------------------- ram


def check_ram(plat: PlatformInfo, info: DockerInfo) -> Result:
    # Never read MemTotal from a failed `docker info`: it is a zeroed 0 there.
    if not info.ok:
        return Result(
            "ram", FAIL, "Docker VM memory unknown: docker daemon unavailable", "fix the docker daemon check first"
        )
    mem = (info.data or {}).get("MemTotal")
    if not isinstance(mem, int) or isinstance(mem, bool) or mem <= 0:
        return Result("ram", FAIL, f"docker reported an invalid MemTotal ({mem!r})", "restart Docker Desktop")
    gib = mem / GIB
    if gib < RAM_FAIL_BELOW_GIB:
        res = Result(
            "ram",
            FAIL,
            f"Docker VM has {gib:.1f} GiB (< {RAM_FAIL_BELOW_GIB})",
            "Docker Desktop > Settings > Resources: raise Memory to 26 GB",
        )
    elif RAM_K8S_MIN_GIB <= gib <= RAM_K8S_MAX_GIB:
        res = Result(
            "ram",
            PASS,
            f"Docker VM has {gib:.1f} GiB, the Kubernetes size (ADR-0010); the full Compose profile sets need 26 GB",
        )
    elif gib < RAM_PASS_MIN_GIB:
        res = Result(
            "ram",
            WARN,
            f"Docker VM has {gib:.1f} GiB (< {RAM_PASS_MIN_GIB}): the full M4 profile set needs 26 GB",
            "raise Memory to 26 GB before enabling the M4 profiles",
        )
    elif gib > RAM_PASS_MAX_GIB:
        res = Result(
            "ram",
            WARN,
            f"Docker VM has {gib:.1f} GiB (> {RAM_PASS_MAX_GIB}): leaves the host short of RAM",
            "lower Memory to 26 GB",
        )
    else:
        res = Result("ram", PASS, f"Docker VM has {gib:.1f} GiB")
    if res.status == PASS and plat.mem_bytes is not None and plat.mem_bytes / GIB < HOST_RAM_MIN_GIB:
        return Result(
            "ram",
            WARN,
            f"{res.message}, but host RAM is {plat.mem_bytes / GIB:.1f} GiB (< {HOST_RAM_MIN_GIB})",
            "the plan assumes a 32 GB host",
        )
    return res


# ---------------------------------------------------------------- ports

# socket_factory(family, type) -> object with bind(addr) and close(); never set SO_REUSEADDR (false "free" on macOS).
SocketFactory = Callable[[int, int], "socket.socket"]


def probe_port(port: int, factory: SocketFactory, has_ipv6: bool) -> str:
    """Return 'free', 'busy' or 'unknown' (cannot probe). Binds both families, no SO_REUSEADDR."""
    families = [(socket.AF_INET, "0.0.0.0")]
    if has_ipv6:
        families.append((socket.AF_INET6, "::"))
    unknown = False
    for fam, addr in families:
        s = factory(fam, socket.SOCK_STREAM)
        try:
            s.bind((addr, port))
        except OSError as e:
            if e.errno == errno.EADDRINUSE:
                return "busy"
            if e.errno == errno.EACCES:
                unknown = True
            elif fam == socket.AF_INET6 and e.errno in (errno.EAFNOSUPPORT, errno.EADDRNOTAVAIL):
                continue  # IPv6 not usable here: skip that family
            else:
                unknown = True
        finally:
            s.close()
    return "unknown" if unknown else "free"


def port_owner(port: int, runner: Runner) -> str:
    try:
        rc, out, _ = runner(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN"], 5)
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    lines = out.strip().splitlines()
    if rc != 0 or len(lines) < 2:
        return ""
    cols = lines[1].split()
    return f"{cols[0]} (pid {cols[1]})" if len(cols) > 1 else ""


def stack_running(runner: Runner, info: DockerInfo) -> bool:
    if not info.ok:
        return False
    try:
        rc, out, _ = runner(
            ["docker", "ps", "-q", "--filter", f"label=com.docker.compose.project={COMPOSE_PROJECT}"], TIMEOUT
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return False
    return rc == 0 and bool(out.strip())


def check_ports(
    ports: dict[str, int],
    profile: str,
    factory: SocketFactory,
    runner: Runner,
    has_ipv6: bool,
    stack_up: bool = False,
) -> Result:
    busy: list[tuple[str, int]] = []
    unknown: list[tuple[str, int]] = []
    for name, port in ports.items():
        state = probe_port(port, factory, has_ipv6)
        if state == "busy":
            busy.append((name, port))
        elif state == "unknown":
            unknown.append((name, port))
    if busy and stack_up:
        return Result("ports", PASS, f"profile {profile}: ports in use by the running {COMPOSE_PROJECT} stack")
    if busy:
        desc = ", ".join(f"{n}:{p} {port_owner(p, runner)}".strip() for n, p in busy)
        return Result(
            "ports",
            FAIL,
            f"profile {profile}: ports already in use: {desc}",
            "stop the owning process or set another PORT_<NAME> in .env (a shell value overrides it)",
        )
    if unknown:
        desc = ", ".join(f"{n}:{p}" for n, p in unknown)
        return Result(
            "ports",
            WARN,
            f"profile {profile}: could not probe {desc}",
            "check permissions; ports below 1024 need privileges",
        )
    return Result("ports", PASS, f"profile {profile}: all {len(ports)} ports free")


class UsageError(Exception):
    pass


def load_ports(path: Path, profile: str) -> dict[str, int]:
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except OSError as e:
        raise UsageError(f"cannot read ports file {path}: {e}") from e
    except tomllib.TOMLDecodeError as e:
        raise UsageError(f"invalid ports file {path}: {e}") from e
    profiles = data.get("profiles", {})
    if profile not in profiles:
        raise UsageError(f"unknown profile {profile!r}; available: {', '.join(sorted(profiles)) or 'none'}")
    ports = profiles[profile]
    for name, port in ports.items():
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535:
            raise UsageError(f"invalid port for {name!r} in profile {profile!r}: {port!r}")
    return dict(ports)


def apply_overrides(ports: dict[str, int], env_file: Path, environ: Mapping[str, str] = os.environ) -> dict[str, int]:
    try:
        values = gen_env.read_values(env_file.read_text())
    except FileNotFoundError:
        values = {}
    except (OSError, UnicodeDecodeError) as e:
        raise UsageError(f"cannot read env file {env_file}: {e}") from e
    out = dict(ports)
    for name in ports:
        var = gen_env.port_var(name)
        raw, source = environ.get(var, ""), "the shell environment"
        if not raw:
            raw, source = values.get(var, ""), str(env_file)
        if not raw:
            continue
        if not raw.isdecimal() or not 1 <= int(raw) <= 65535:
            raise UsageError(f"invalid {var} in {source}: {raw!r}")
        out[name] = int(raw)
    return out


# ---------------------------------------------------------------- ollama (ai profile)

AI_PROFILE = "ai"
DEFAULT_OLLAMA_MODELS = (
    "qwen2.5:7b",
    "nomic-embed-text",
)  # ADR-0008 s1; overridden by OLLAMA_CHAT_MODEL / OLLAMA_EMBED_MODEL
AI_VM_MAX_GIB = (
    24.5  # ADR-0008 s8: the 7B needs about 4.9 GiB of host RAM, so the Docker VM stays at 24 GiB for the ai demos
)
# fetch(url, timeout) -> response body; raises OSError (URLError is one) when nothing answers
Fetch = Callable[[str, int], str]


def http_fetch(url: str, timeout: int) -> str:
    with urllib.request.urlopen(url, timeout=timeout) as r:  # noqa: S310 - the URL is built from a host and a port
        return r.read().decode()


def ollama_models(env_values: Mapping[str, str], environ: Mapping[str, str] = os.environ) -> tuple[str, ...]:
    def get(name: str, default: str) -> str:
        return environ.get(name) or env_values.get(name) or default

    return (get("OLLAMA_CHAT_MODEL", DEFAULT_OLLAMA_MODELS[0]), get("OLLAMA_EMBED_MODEL", DEFAULT_OLLAMA_MODELS[1]))


def check_ollama(port: int, models: Sequence[str], fetch: Fetch) -> Result:
    """Ollama is host-native (ADR-0008 s1): it must answer on the host port and have both models pulled."""
    fix_up = "install Ollama (https://ollama.com) and start it: `ollama serve`"
    try:
        body = fetch(f"http://127.0.0.1:{port}/api/tags", 5)
        tags = {m.get("name", "") for m in json.loads(body).get("models", [])}
    except (OSError, ValueError, AttributeError) as e:
        return Result("ollama", FAIL, f"Ollama does not answer on 127.0.0.1:{port} ({e})", fix_up)
    # `name` is `model:tag`; a model given without a tag means `:latest`
    missing = [m for m in models if m not in tags and f"{m}:latest" not in tags]
    if missing:
        return Result(
            "ollama",
            FAIL,
            f"Ollama is up on port {port} but models are not pulled: {', '.join(missing)}",
            "; ".join(f"ollama pull {m}" for m in missing),
        )
    return Result("ollama", PASS, f"Ollama answers on port {port}, models pulled: {', '.join(models)}")


def check_langsmith(env_values: Mapping[str, str], environ: Mapping[str, str] = os.environ) -> Result:
    """ADR-0009 s4: LangSmith tracing sends traces off the host, so warn when it is on (flag and key both set)."""

    def get(name: str) -> str:
        return environ.get(name) or env_values.get(name) or ""

    if get("LANGSMITH_TRACING").lower() == "true" and get("LANGSMITH_API_KEY"):
        return Result(
            "langsmith",
            WARN,
            "LangSmith tracing is on: questions, prompts, queries and answers leave this host (rows are redacted)",
            "set LANGSMITH_TRACING=false in .env to keep everything local",
        )
    return Result("langsmith", PASS, "LangSmith tracing is off: nothing leaves the host")


def check_ai_vm_ram(info: DockerInfo, chat_model: str) -> Result:
    mem = (info.data or {}).get("MemTotal") if info.ok else None
    if not isinstance(mem, int) or isinstance(mem, bool) or mem <= 0 or "7b" not in chat_model.lower():
        return Result("ai_vm_ram", PASS, "no host RAM conflict between the Docker VM and the local model")
    gib = mem / GIB
    if gib > AI_VM_MAX_GIB:
        return Result(
            "ai_vm_ram",
            WARN,
            f"Docker VM has {gib:.1f} GiB and {chat_model} needs about 4.9 GiB of host RAM: the host may swap",
            "for the ai demos set Docker Desktop Memory to 24 GB, or use OLLAMA_CHAT_MODEL=qwen2.5-coder:3b",
        )
    return Result("ai_vm_ram", PASS, f"Docker VM has {gib:.1f} GiB, enough host RAM left for {chat_model}")


# ---------------------------------------------------------------- output / main


def summarize(results: Sequence[Result]) -> dict[str, int]:
    return {
        "pass": sum(r.status == PASS for r in results),
        "warn": sum(r.status == WARN for r in results),
        "fail": sum(r.status == FAIL for r in results),
    }


def exit_code(results: Sequence[Result], strict: bool) -> int:
    s = summarize(results)
    return 1 if s["fail"] or (strict and s["warn"]) else 0


def render_text(results: Sequence[Result], color: bool) -> str:
    codes = {PASS: "32", WARN: "33", FAIL: "31"}
    lines = []
    for r in results:
        tag = f"[{r.status}]"
        if color:
            tag = f"\033[{codes[r.status]}m{tag}\033[0m"
        lines.append(f"{tag} {r.message}")
        if r.status != PASS and r.fix:
            lines.append(f"       fix: {r.fix}")
    s = summarize(results)
    warn = "warning" if s["warn"] == 1 else "warnings"
    lines.append(f"doctor: {s['pass']} passed, {s['warn']} {warn}, {s['fail']} failed")
    return "\n".join(lines)


def render_json(results: Sequence[Result]) -> str:
    return json.dumps({"checks": [asdict(r) for r in results], "summary": summarize(results)}, indent=2)


def run_checks(
    runner: Runner,
    factory: SocketFactory,
    plat: PlatformInfo,
    ports: dict[str, int],
    profile: str,
    which: Callable[[str], str | None] = shutil.which,
    has_ipv6: bool = False,
    ollama: tuple[int, Sequence[str], Fetch] | None = None,
) -> list[Result]:
    info = read_docker_info(runner, which)
    results = [
        check_docker_cli(info),
        check_docker_daemon(info),
        check_compose(runner, info),
        check_kustomize(runner),
        check_arch(plat, info),
        check_ram(plat, info),
        check_ports(ports, profile, factory, runner, has_ipv6, stack_running(runner, info)),
    ]
    if ollama is not None:  # only for the ai profile
        port, models, fetch = ollama
        results += [check_ollama(port, models, fetch), check_ai_vm_ram(info, models[0])]
    return results


def read_env_values(env_file: Path) -> dict[str, str]:
    try:
        return gen_env.read_values(env_file.read_text())
    except (OSError, UnicodeDecodeError):
        return {}


def ollama_port(ports_file: Path, env_values: Mapping[str, str], environ: Mapping[str, str] = os.environ) -> int:
    """Host port of Ollama: `[host_native.ai] ollama` of ports.toml, or PORT_OLLAMA from the shell or the env file."""
    try:
        with open(ports_file, "rb") as f:
            port = tomllib.load(f).get("host_native", {}).get("ai", {}).get("ollama", 11434)
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise UsageError(f"cannot read ports file {ports_file}: {e}") from e
    raw = environ.get("PORT_OLLAMA") or env_values.get("PORT_OLLAMA") or str(port)
    if not raw.isdecimal() or not 1 <= int(raw) <= 65535:
        raise UsageError(f"invalid PORT_OLLAMA: {raw!r}")
    return int(raw)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="doctor", description="Preflight checks for the lakehouse-lab stack.")
    p.add_argument(
        "--profile",
        default=os.environ.get("PROFILE", DEFAULT_PROFILE),
        help=f"port profile (default {DEFAULT_PROFILE})",
    )
    p.add_argument("--ports-file", type=Path, default=DEFAULT_PORTS_FILE, help="TOML file with the profile port tables")
    p.add_argument(
        "--env-file",
        type=Path,
        default=Path(os.environ.get("LAKEHOUSE_ENV_FILE") or ROOT / ".env"),
        help="env file whose PORT_<NAME> values override the ports file (shell PORT_<NAME> values override both)",
    )
    p.add_argument("--strict", action="store_true", help="treat warnings as failures")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)  # argparse exits 2 on usage errors
    try:
        ports = apply_overrides(load_ports(args.ports_file, args.profile), args.env_file)
        plat = gather_platform(subprocess_runner)
        ollama = None
        if args.profile == AI_PROFILE:
            env_values = read_env_values(args.env_file)
            ollama = (
                ollama_port(args.ports_file, env_values),
                ollama_models(env_values),
                http_fetch,
            )
        results = run_checks(
            subprocess_runner, socket.socket, plat, ports, args.profile, has_ipv6=socket.has_ipv6, ollama=ollama
        )
        if ollama is not None:
            results.append(check_langsmith(env_values))
    except UsageError as e:
        print(f"doctor: error: {e}", file=sys.stderr)
        return 2
    except Exception as e:  # noqa: BLE001 - never crash with a traceback
        print(f"doctor: internal error: {e!r}", file=sys.stderr)
        return 2
    if args.json:
        print(render_json(results))
    else:
        print(render_text(results, sys.stdout.isatty() and "NO_COLOR" not in os.environ))
    return exit_code(results, args.strict)


if __name__ == "__main__":
    sys.exit(main())
