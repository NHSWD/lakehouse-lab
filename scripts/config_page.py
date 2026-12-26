#!/usr/bin/env python3
"""`make config`: a local page to change the host ports of deploy/ports.toml. Stdlib only.

Save writes `PORT_<NAME>` lines into the env file (LAKEHOUSE_ENV_FILE, by default .env) and nothing else.
Apply takes the stack lock, runs `make up` for the installed profiles and then governance/apply_realm.py.

The server listens on 127.0.0.1 only. Every /api request needs the token of this start (in the fragment of the printed
URL, so that it is in no request line), a loopback `Host` and, for a change, the page's own `Origin`.

Usage: config_page.py
"""

from __future__ import annotations

import json
import os
import secrets
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.request
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves the script's directory off sys.path

import doctor  # noqa: E402
import labconfig  # noqa: E402
import labflipt  # noqa: E402
from gen_env import ASSIGN, port_var, read_values  # noqa: E402
from kube.cluster import Cluster  # noqa: E402
from kube.common import SUPPORTED, Refused, ns  # noqa: E402
from kube.forward import forward_plan, listening, spawn  # noqa: E402
from labflipt import HIGHEST, LOWEST, RESERVED  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PAGE = ROOT / "scripts" / "config_page.html"
MAX_BODY = 16 * 1024
PROFILES = tuple(p for p in SUPPORTED if p != "cert-manager")
KEYCLOAK_WAIT_SECONDS = 300


class Invalid(Exception):
    """Refused changes: port name (or "" for the whole request) -> reason."""

    def __init__(self, errors: dict[str, str]):
        super().__init__("; ".join(f"{n}: {r}" if n else r for n, r in errors.items()))
        self.errors = errors


# ---------------------------------------------------------------- ports: read, check, write


def port_tables(root: Path) -> tuple[dict[str, dict[str, int]], dict[str, int]]:
    """(profile -> name -> default host port, name -> port of a host process) of deploy/ports.toml."""
    data = tomllib.loads((root / "deploy" / "ports.toml").read_text())
    native = {n: p for t in data.get("host_native", {}).values() for n, p in t.items()}
    return data["profiles"], native


def lab_forward(port: int, plan: list[tuple], runner: doctor.Runner) -> tuple[str, int] | None:
    """(Service, container port) if everything listening on `port` is one forward of this lab, else None."""
    try:
        rc, out, _ = runner(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"], 5)
        pids = sorted(set(out.split())) if rc == 0 else []
        found = set()
        for pid in pids:
            rc, command, _ = runner(["ps", "-o", "command=", "-p", pid], 5)
            args = command.split()
            match = None
            if rc == 0 and args and Path(args[0]).name == "kubectl" and "port-forward" in args:
                for namespace, svc, _, cport in plan:
                    wanted = {"minikube", namespace, f"svc/{svc}", f"{port}:{cport}"}
                    if wanted <= set(args):
                        match = (svc, cport)
            if match is None:
                return None
            found.add(match)
    except OSError, subprocess.TimeoutExpired:
        return None
    return found.pop() if len(found) == 1 else None


class Ports:
    """The host ports of one checkout: deploy/ports.toml, its env file and the shell."""

    def __init__(
        self,
        root: Path = ROOT,
        env_file: Path | None = None,
        environ: dict[str, str] | None = None,
        factory: doctor.SocketFactory = socket.socket,
        runner: doctor.Runner = doctor.subprocess_runner,
        has_ipv6: bool = socket.has_ipv6,
    ):
        self.root = root
        self.env_file = Path(env_file) if env_file else labconfig.env_path(root)
        self.environ = dict(os.environ) if environ is None else environ
        self.factory, self.runner, self.has_ipv6 = factory, runner, has_ipv6
        self.connect = labflipt.connect

    def rows(self) -> list[dict]:
        """One row per host port: default, `.env` override, shell override and the value in effect."""
        tables, native = port_tables(self.root)
        labconfig.overrides(self.root, self.env_file, self.environ)  # an env file the loader refuses is refused here
        file = read_values(self.env_file.read_text()) if self.env_file.exists() else {}
        stored = self.stored()
        rows = []
        for profile, table in tables.items():
            for name, default in table.items():
                var = port_var(name)
                override = int(file[var]) if file.get(var) else stored.get(var)
                shell = int(self.environ[var]) if self.environ.get(var) else None
                rows.append(
                    {
                        "profile": profile,
                        "name": name,
                        "default": default,
                        "override": override,
                        "shell": shell,
                        "port": shell or override or default,
                        "editable": True,
                    }
                )
        for name, default in native.items():
            rows.append(
                {
                    "profile": "host process (not moved from here)",
                    "name": name,
                    "default": default,
                    "override": None,
                    "shell": None,
                    "port": default,
                    "editable": False,
                }
            )
        return rows

    def stored(self) -> dict[str, int]:
        """PORT_<NAME> -> port, where Flipt moved it off the file's."""
        values = labflipt.stack_values(self.root, labflipt.reading(self.root))
        return {name: int(v) for name, v in values.items() if name.startswith("PORT_")}

    def held(self, name: str, port: int) -> str | None:
        """Why `port` cannot be given to `name` because something listens on it, or None."""
        state = doctor.probe_port(port, self.factory, self.has_ipv6)
        if state == "free":
            return None
        if state == "unknown":
            return f"could not check whether port {port} is free"
        tables = labconfig.port_tables(self.root, labconfig.load(self.root, self.env_file, self.environ))
        plan = forward_plan(tables, PROFILES)
        holder = lab_forward(port, plan, self.runner)
        if holder:
            # which forward of the plan is `name`: the same Service and container port
            single = {"profiles": {p: {n: v for n, v in t.items() if n == name} for p, t in tables["profiles"].items()}}
            mine = forward_plan(single | {"container": tables["container"]}, PROFILES)
            if mine and (mine[0][1], mine[0][3]) == holder:
                return None
            return f"port {port} is in use by make forward for {holder[0]}: stop make forward first"
        owner = doctor.port_owner(port, self.runner)
        return f"port {port} is already in use" + (f" by {owner}" if owner else "")

    def plan_changes(self, changes: dict) -> dict[str, int | None]:
        """`PORT_<NAME>` -> new value (None: remove the line) for `changes` (name -> port, or None to reset).

        Raises `Invalid` with every refused port; then nothing is to be written.
        """
        rows = {r["name"]: r for r in self.rows()}
        errors: dict[str, str] = {}
        final = {name: r["port"] for name, r in rows.items()}
        writes: dict[str, int | None] = {}
        moved: list[str] = []
        for name, value in changes.items():
            row = rows.get(name)
            if row is None or not row["editable"]:
                errors[""] = "unknown port name"
                continue
            if value is not None and type(value) is not int:
                errors[name] = "not a whole number"
                continue
            if value == row["port"]:
                continue
            if value is None and row["override"] is None:
                continue
            if row["shell"] is not None:
                errors[name] = f"{port_var(name)} is set in the shell, which overrides the env file: unset it first"
                continue
            new = row["default"] if value is None else value
            writes[port_var(name)] = None if new == row["default"] else new
            final[name] = new
            if new != row["port"]:
                moved.append(name)
        for name in moved:
            port = final[name]
            if port in RESERVED:
                errors[name] = f"port {port} is reserved ({RESERVED[port]})"
            elif not LOWEST <= port <= HIGHEST:
                errors[name] = f"out of range: use {LOWEST} to {HIGHEST}"
            elif twins := [other for other, p in final.items() if p == port and other != name]:
                errors[name] = f"duplicate: port {port} is also the port of {', '.join(twins)}"
            elif reason := self.held(name, port):
                errors[name] = reason
        if errors:
            raise Invalid(errors)
        return writes

    def save(self, changes: dict) -> list[str]:
        """Check and write `changes`, to Flipt where it is installed and to the env file otherwise; returns the names
        of the variables written or removed."""
        if not self.env_file.exists():
            raise Invalid({"": f"no env file at {self.env_file}: run make up, or set LAKEHOUSE_ENV_FILE"})
        labflipt.forget()
        state = labflipt.reading(self.root).state
        if state == "unreachable":
            raise Invalid({"": "Flipt is installed but cannot be reached: nothing was saved. Run make up first"})
        writes = self.plan_changes(changes)
        if not writes:
            return []
        if state == "ok":
            self.save_to_flipt(writes)
            writes_to_file = dict.fromkeys(writes)  # a line left in the env file would override Flipt
        else:
            writes_to_file = writes
        write_env(self.env_file, writes_to_file)
        return sorted(writes)

    def save_to_flipt(self, writes: dict[str, int | None]) -> None:
        values = labconfig.load(self.root, self.env_file, self.environ)
        defaults = labflipt.port_values(self.root)["host"]
        group = next(g["key"] for g in labflipt.read_groups(self.root) if g.get("ports") == "host")
        try:
            with self.connect(int(values["CPORT_FLIPT"])) as base:
                request = labflipt.http_request(base, values["FLIPT_API_TOKEN"])
                for name, port in writes.items():
                    labflipt.set_value(request, group, name, str(port or defaults[name]))
        except labflipt.Unreachable as e:
            raise Invalid({"": f"Flipt refused the change: {e}"}) from e
        finally:
            labflipt.forget()


def rewrite(text: str, writes: dict[str, int | None]) -> str:
    """`text` with the lines of the names in `writes` replaced or removed; every other line is kept byte for byte."""
    lines = text.splitlines(keepends=True)
    at: dict[str, list[int]] = {}
    for i, line in enumerate(lines):
        m = ASSIGN.match(line.rstrip("\r\n"))
        if m and m.group(1) in writes:
            at.setdefault(m.group(1), []).append(i)
    newline = "\r\n" if "\r\n" in text else "\n"
    added = []
    for name, value in writes.items():
        found = at.get(name, [])
        for i in found:
            lines[i] = ""
        if value is None:
            continue
        if found:  # where the assignment in effect was: the last one wins
            lines[found[-1]] = f"{name}={value}{newline}"
        else:
            added.append(f"{name}={value}{newline}")
    out = "".join(lines)
    if added and out and not out.endswith(("\n", "\r")):
        out += newline
    return out + "".join(added)


def write_env(env_file: Path, writes: dict[str, int | None]) -> None:
    """Replace the env file in one step, with its mode; a half-written file of secrets is never left behind."""
    target = env_file.resolve()  # a symlinked .env stays a symlink
    mode = stat.S_IMODE(target.stat().st_mode)
    with open(target, newline="") as f:
        text = rewrite(f.read(), writes)
    fd, tmp = tempfile.mkstemp(prefix=".env.tmp-", dir=target.parent)  # 0600
    try:
        with os.fdopen(fd, "w", newline="") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    finally:
        Path(tmp).unlink(missing_ok=True)


# ---------------------------------------------------------------- apply


def run_command(argv: list[str], env: dict[str, str]) -> int:
    """A command of Apply. Its output goes to the terminal of `make config`, as if typed there: never to the page."""
    return subprocess.run(argv, cwd=ROOT, env=env).returncode


def installed_profiles(cluster: Cluster) -> list[str]:
    cluster.guard()
    return [p for p in PROFILES if cluster.helm("list", "-n", ns(p), "-q").strip()]


def keycloak_answers(port: int) -> bool:
    try:
        with urllib.request.urlopen(f"http://localhost:{port}/realms/master", timeout=5):
            return True
    except OSError:
        return False


class Apply:
    """One Apply at a time: the stack lock, `make up`, the realm; the lock is released however it ends."""

    def __init__(
        self,
        ports: Ports,
        cluster: Cluster | None = None,
        run: Callable[[list[str], dict[str, str]], int] = run_command,
        profiles: Callable[[Cluster], list[str]] = installed_profiles,
        spawn: Callable = spawn,
        listening: Callable[[int], bool] = listening,
        answers: Callable[[int], bool] = keycloak_answers,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.ports = ports
        self.cluster = cluster or Cluster()
        self.run, self.profiles, self.spawn = run, profiles, spawn
        self.listening, self.answers, self.sleep = listening, answers, sleep
        self.busy = threading.Lock()  # held while an Apply runs; Save takes it too
        self.thread: threading.Thread | None = None
        self.status = {"running": False, "ok": None, "message": ""}

    def start(self) -> bool:
        """False if an Apply (or a Save) is running."""
        if not self.busy.acquire(blocking=False):
            return False
        self.status = {"running": True, "ok": None, "message": "taking the stack lock"}
        # not a daemon, although the request thread that calls this is one: the exit must wait for the lock's release
        self.thread = threading.Thread(target=self._run, daemon=False)
        self.thread.start()
        return True

    def _run(self) -> None:
        ok, message = False, "Apply failed unexpectedly: see the terminal of make config"
        try:
            ok, message = True, self.apply()
        except Refused as e:
            ok, message = False, str(e)
        finally:
            self.status = {"running": False, "ok": ok, "message": message}
            print(f"config: {message}", flush=True)
            self.busy.release()

    def _step(self, message: str) -> None:
        self.status = {"running": True, "ok": None, "message": message}
        print(f"config: {message}", flush=True)

    def _env(self) -> dict[str, str]:
        env = {k: v for k, v in self.ports.environ.items() if k not in ("MAKEFLAGS", "MFLAGS", "MAKELEVEL")}
        return env | {"LAKEHOUSE_ENV_FILE": str(self.ports.env_file.absolute())}

    def _make(self, *args: str) -> int:
        return self.run(["make", "--no-print-directory", "-f", str(self.ports.root / "Makefile"), *args], self._env())

    def apply(self) -> str:
        if self._make("stack-lock"):
            common = subprocess.run(
                ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
                cwd=self.ports.root,
                capture_output=True,
                text=True,
            ).stdout.strip()
            owner = Path(common, "stack-lock", "owner")
            held = owner.read_text().strip() if common and owner.is_file() else "unknown"
            raise Refused(f"the stack lock is held by: {held}. Nothing was run.")
        try:
            profiles = self.profiles(self.cluster)
            if not profiles:
                raise Refused("no profile is installed, so there is nothing to apply: run make up")
            self._step(f"running make up for {', '.join(profiles)} (several minutes; output is in the terminal)")
            if self._make("up", f"PROFILES={','.join(profiles)}"):
                raise Refused("make up failed: see the terminal of make config. The realm was not applied.")
            self._step("applying the Keycloak realm")
            self.apply_realm()
        finally:
            if self._make("stack-unlock"):
                print("config: could not release the stack lock: run make stack-unlock", flush=True)
        return "Applied. Restart make forward (Ctrl-C, then run it again) to open the new ports."

    def apply_realm(self) -> None:
        """governance/apply_realm.py against Keycloak on its configured port, forwarding that port if nothing does."""
        tables = self.cluster.ports()
        plan = [f for f in forward_plan(tables, ["governance"]) if f[1] == "keycloak"]
        namespace, svc, port, cport = plan[0]
        forward = None
        try:
            end = time.monotonic() + KEYCLOAK_WAIT_SECONDS
            while True:
                if not self.listening(port) and (forward is None or forward.poll() is not None):
                    forward = self.spawn(namespace, svc, port, cport)
                    self.sleep(1)
                # the realm is applied with the admin password: only ever to this lab's forward
                if self.listening(port):
                    if lab_forward(port, plan, self.ports.runner) != (svc, cport):
                        raise Refused(
                            f"port {port} of Keycloak is in use by another program: the realm was not applied"
                        )
                    if self.answers(port):
                        break
                if time.monotonic() > end:
                    raise Refused(f"Keycloak did not answer on port {port}: the realm was not applied")
                self.sleep(2)
            script = str(self.ports.root / "governance" / "apply_realm.py")
            if self.run([sys.executable, "-I", script, "--env", str(self.ports.env_file.absolute())], self._env()):
                raise Refused("applying the realm failed: see the terminal of make config")
        finally:
            if forward is not None:
                forward.kill()  # not terminate(): one started after a signal may inherit that SIGTERM is ignored
                forward.wait()


# ---------------------------------------------------------------- server


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, ports: Ports, apply: Apply, port: int = 0):
        super().__init__(("127.0.0.1", port), Handler)
        self.ports, self.apply = ports, apply
        self.token = secrets.token_urlsafe(32)
        self.hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}/#{self.token}"


class Handler(BaseHTTPRequestHandler):
    server: Server
    timeout = 30

    def log_message(self, format, *args):  # noqa: A002 - the base class's signature
        pass

    def send(self, status: int, body: bytes, kind: str, script_nonce: str = "") -> None:
        self.send_response(status)
        script = f"; script-src 'nonce-{script_nonce}'; style-src 'nonce-{script_nonce}'; connect-src 'self'"
        for name, value in (
            ("Content-Type", kind),
            ("Content-Length", str(len(body))),
            ("Cache-Control", "no-store"),
            ("Referrer-Policy", "no-referrer"),
            ("X-Content-Type-Options", "nosniff"),
            ("X-Frame-Options", "DENY"),
            (
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'" + (script if script_nonce else ""),
            ),
        ):
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def json(self, status: int, data: dict) -> None:
        self.send(status, json.dumps(data).encode(), "application/json")

    def refused(self, *, api: bool, change: bool) -> str:
        """Why the request is not the page's own, or an empty string."""
        host = self.headers.get("Host", "")
        if host not in self.server.hosts:
            return "wrong Host"
        origin = self.headers.get("Origin")
        if (change or origin is not None) and origin != f"http://{host}":
            return "wrong Origin"
        token = self.headers.get("X-Token", "").encode()
        if api and not secrets.compare_digest(token, self.server.token.encode()):
            return "wrong token: open the URL that make config printed"
        return ""

    def do_GET(self) -> None:  # noqa: N802 - the base class's name
        api = self.path == "/api/state"
        if reason := self.refused(api=api, change=False):
            self.json(403, {"error": reason})
        elif api:
            try:
                ports, error = self.server.ports.rows(), ""
            except (OSError, ValueError) as e:  # neither holds a value of the env file
                ports, error = [], str(e)
            flags = next((f"http://localhost:{r['port']}/" for r in ports if r["name"] == "flipt"), "")
            self.json(200, {"ports": ports, "flags": flags, "error": error, "apply": self.server.apply.status})
        elif self.path == "/":
            nonce = secrets.token_urlsafe(16)
            page = PAGE.read_text().replace("__NONCE__", nonce)
            self.send(200, page.encode(), "text/html; charset=utf-8", nonce)
        else:
            self.json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - the base class's name
        if reason := self.refused(api=True, change=True):
            self.json(403, {"error": reason})
        elif self.path == "/api/apply":
            if self.server.apply.start():
                self.json(202, {})
            else:
                self.json(409, {"error": "an Apply is already running"})
        elif self.path == "/api/save":
            self.save()
        else:
            self.json(404, {"error": "not found"})

    def save(self) -> None:
        try:
            length = int(self.headers.get("Content-Length", ""))
            if self.headers.get("Content-Type") != "application/json" or not 0 < length <= MAX_BODY:
                raise ValueError
            changes = json.loads(self.rfile.read(length))["changes"]
            if not isinstance(changes, dict):
                raise ValueError
        except ValueError, KeyError, TypeError:
            self.json(400, {"error": "bad request"})
            return
        if not self.server.apply.busy.acquire(blocking=False):
            self.json(409, {"error": "an Apply is running: save when it has finished"})
            return
        try:
            written = self.server.ports.save(changes)
        except Invalid as e:
            self.json(422, {"errors": e.errors})
        except (OSError, ValueError) as e:
            self.json(500, {"error": f"not saved: {e}"})
        else:
            self.json(200, {"written": written})
        finally:
            self.server.apply.busy.release()


STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)


def interrupt(*_) -> None:
    """The first of STOP_SIGNALS stops the server; later ones must not end the wait for a running Apply."""
    for sig in STOP_SIGNALS:
        signal.signal(sig, signal.SIG_IGN)
    raise KeyboardInterrupt


def main() -> int:
    ports = Ports()
    server = Server(ports, Apply(ports))
    for sig in STOP_SIGNALS:
        signal.signal(sig, interrupt)
    print(f"ports of {ports.env_file}\nopen {server.url}\nCtrl-C stops", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        if server.apply.thread is not None:
            server.apply.thread.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
