"""The host's side of Flipt (ADR-0018): what `make up` seeds and what every host script reads back.

The files of deploy/ only seed flags that Flipt does not have yet. An installed Flipt that cannot be read is an error:
nothing stands in for it. The files are read in its place only where there is no Flipt at all (first install, CI).
Stdlib only.
"""

from __future__ import annotations

import contextlib
import copy
import json
import re
import subprocess
import sys
import threading
import tomllib
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves the script's directory off sys.path

import labconfig  # noqa: E402
from gen_env import expand_ports, load_ports  # noqa: E402
from kube import encryption  # noqa: E402
from kube.common import CONTEXT, ns  # noqa: E402

GROUPS = "deploy/config/flipt/groups.toml"
NAMESPACES = "/api/v2/environments/default/namespaces"
RESERVED = {80: "HTTP", 443: "HTTPS", 5000: "AirPlay on macOS", 7000: "AirPlay on macOS"}
LOWEST, HIGHEST = 1024, 65535
BUDGET_TABLES = {"profiles", "k8s", "k8s.requests", "combination"}
# the settings.toml flags that the services read while they run; `make up` puts them into no ConfigMap
LIVE = {
    "AI_LLM_PROVIDER": "with the next chat question",
    "LANGSMITH_TRACING": "with the next chat question",
    "RUNTIME__DLTHUB_TELEMETRY": "when the pipelines run next",
}

# (method, path, body, headers) -> (HTTP status, decoded JSON body)
Request = Callable[..., "tuple[int, dict]"]


class Unreachable(Exception):
    pass


@dataclass(frozen=True)
class Reading:
    """state: absent (no lab, or a first install) or ok; values: (group, flag) -> its value."""

    state: str
    values: Mapping[tuple[str, str], str] = field(default_factory=dict)


_cache: dict[Path, Reading] = {}
_lock = threading.Lock()


def resources(namespace: str) -> str:
    return f"{NAMESPACES}/{namespace}/resources"


# ---- what the files declare ----


def budget_values(budgets: Mapping, table: str) -> dict[str, str]:
    """name -> value of one table of budgets.toml; a list of profiles becomes a comma separated string."""
    if table == "combination":
        return {
            re.sub(r"[^A-Za-z0-9]+", "-", c["name"]).strip("-").lower(): ",".join(c["profiles"]) for c in budgets[table]
        }
    node = budgets
    for part in table.split("."):
        node = node[part]
    return {name: str(value) for name, value in node.items() if not isinstance(value, dict)}


def port_values(root: Path) -> dict[str, dict[str, str]]:
    """{"host": PORT_<NAME> -> port, "container": CPORT_<NAME> -> port} of deploy/ports.toml."""
    ports = load_ports(root / "deploy" / "ports.toml")
    return {
        "host": {n: str(p) for n, p in ports.items() if n.startswith("PORT_")},
        "container": {n: str(p) for n, p in ports.items() if n.startswith("CPORT_")},
    }


def file_budgets(root: Path) -> dict:
    return tomllib.loads((root / "deploy" / "budgets.toml").read_text())


def read_groups(root: Path) -> list[dict]:
    return tomllib.loads((root / GROUPS).read_text())["group"]


def _about(source: str, effect: str, what: str) -> str:
    """The description of every flag: the warning first, so that the list in the UI shows it."""
    return (
        f"WARNING: changing this can break the running stack. A change here takes effect {effect}. "
        f"deploy/{source} only seeded this flag. {what}"
    )


def declared(root: Path) -> list[tuple[dict, dict[str, dict]]]:
    """(group, name -> flag) of every group of groups.toml: all of settings.toml, ports.toml and budgets.toml, from the
    files alone, so no secret can get in. They only seed: a flag Flipt already has keeps its value."""
    settings, flags = labconfig.read_settings(root)
    ports = port_values(root)
    budgets = file_budgets(root)
    groups = read_groups(root)

    named = sorted(n for g in groups for n in g.get("settings", []))
    if named != sorted([*settings, *flags]):
        wrong = sorted(set(named) ^ {*settings, *flags}) or sorted({n for n in named if named.count(n) > 1})
        raise labconfig.ConfigError(
            f"{GROUPS}: every name of settings.toml belongs to exactly one group: {', '.join(wrong)}"
        )
    if sorted(g["budgets"] for g in groups if "budgets" in g) != sorted(BUDGET_TABLES) or set(budgets) != {
        t.split(".")[0] for t in BUDGET_TABLES
    }:
        raise labconfig.ConfigError(f"{GROUPS}: every table of budgets.toml belongs to exactly one group")
    if sorted(g["ports"] for g in groups if "ports" in g) != sorted(ports):
        raise labconfig.ConfigError(f"{GROUPS}: host and container ports each belong to exactly one group")

    def one(value: str, source: str, what: str, effect: str = "on the next make up") -> dict:
        return {"default": value, "allowed": [value], "about": _about(source, effect, what)}

    result = []
    for group in groups:
        found = {}
        for name in group.get("settings", []):
            if name in flags:
                about = _about("settings.toml", LIVE.get(name, "on the next make up"), flags[name]["about"])
                found[name] = flags[name] | {"about": about}
            else:
                found[name] = one(settings[name], "settings.toml", f"[settings] {name}.")
        if kind := group.get("ports"):
            for name, value in ports[kind].items():
                if kind == "host":
                    found[name] = one(value, "ports.toml", f"Host port {name}.")
                else:
                    what = f"Container port {name}. The charts fix it: make up refuses any other value."
                    found[name] = one(value, "ports.toml", what, "never")
        if table := group.get("budgets"):
            for name, value in budget_values(budgets, table).items():
                found[name] = one(value, "budgets.toml", f"[{table}] {name}.")
        result.append((group, found))
    return result


# ---- reaching Flipt ----


def run_command(argv, stdin: str | None = None, timeout: int = 60) -> tuple[int, str, str]:
    try:
        done = subprocess.run(argv, input=stdin, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, "", str(e)
    return done.returncode, done.stdout, done.stderr


def http_request(base: str, token: str = "") -> Request:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # loopback only: never through a proxy

    def request(method: str, path: str, body: dict | None = None, headers: Mapping | None = None) -> tuple[int, dict]:
        sent = {"Content-Type": "application/json", **(headers or {})}
        if token:
            sent["Authorization"] = f"Bearer {token}"
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(base + path, data=data, headers=sent, method=method)
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            return e.code, {"message": e.read().decode(errors="replace")[:300]}
        except (OSError, ValueError) as e:
            raise Unreachable(str(e)) from e

    return request


@contextlib.contextmanager
def connect(container_port: int) -> Iterator[str]:
    """The base URL of Flipt's API through a port-forward of its own, on a port the system picks. It needs neither
    `make forward` nor the sign-in proxy, so a moved host port never locks anybody out."""
    command = ["kubectl", "--context", CONTEXT, "-n", ns("core"), "port-forward", "--address", "127.0.0.1"]
    try:
        forward = subprocess.Popen(
            [*command, "statefulset/flipt", f":{container_port}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )
    except OSError as e:
        raise Unreachable(str(e)) from e
    give_up = threading.Timer(20, forward.kill)
    give_up.start()
    try:
        listening = re.search(r"127\.0\.0\.1:(\d+)", forward.stdout.readline())
        give_up.cancel()
        if not listening:
            raise Unreachable("kubectl port-forward to Flipt did not start")
        yield f"http://127.0.0.1:{listening[1]}"
    finally:
        give_up.cancel()
        forward.kill()
        forward.wait()
        forward.stdout.close()


def running_port(run=run_command) -> int | None:
    """The container port of the installed Flipt. None only where there is no Flipt yet: no lab, or a first install."""
    jsonpath = "jsonpath={.spec.template.spec.containers[0].ports[0].containerPort}"
    command = ["kubectl", "--context", CONTEXT, "-n", ns("core"), "get", "statefulset", "flipt", "--ignore-not-found"]
    rc, out, err = run([*command, "--request-timeout=10s", "-o", jsonpath], None, 30)
    if rc:
        if (encryption.minikube_home() / "profiles" / CONTEXT / "config.json").exists():
            raise Unreachable(f"the cluster does not answer (is minikube stopped?): {err.strip()[-200:]}")
        return None
    return int(out) if out.strip().isdigit() else None


def evaluate(request: Request, root: Path) -> dict[tuple[str, str], str]:
    """Every value of every group, through the evaluation API, which needs no credential. Only a flag that Flipt does
    not have is left out; one that it has and that gives no value is refused."""
    values = {}
    context = {"context": {"targetingKey": "lab"}}
    for group, flags in declared(root):
        key = group["key"]
        headers = {"X-Flipt-Namespace": key}
        status, body = request("POST", "/ofrep/v1/evaluate/flags", context, headers)
        if status == 404:  # a group that the next `make up` creates
            continue
        if status != 200:
            raise Unreachable(f"HTTP {status} for group {key}")
        # a variant flag without a default variant answers with an empty value
        answered = {f["key"]: f["value"] for f in body.get("flags", []) if f.get("value", "") != ""}
        for name in flags:
            if name in answered:
                value = answered[name]
                values[key, name] = str(value).lower() if isinstance(value, bool) else str(value)
                continue
            # the answer for the group leaves out a disabled variant flag: asked alone, only a missing flag is a 404
            status, _ = request("POST", f"/ofrep/v1/evaluate/flags/{name}", context, headers)
            if status == 200:
                why = "it gives no value: it is disabled or has no default variant. Enable it and pick one"
                raise _refuse(root, key, name, why)
            if status != 404:
                raise Unreachable(f"HTTP {status} for flag {key}/{name}")
    return values


def fetch(root: Path, run=run_command, connect=connect) -> Reading:
    """What Flipt holds. Nothing stands in for one that cannot be read: that is an error."""
    command = ["kubectl", "--context", CONTEXT, "-n", ns("core"), "rollout", "status", "statefulset/flipt"]
    try:
        port = running_port(run)
        if port is None:
            return Reading("absent")
        rc, _, err = run([*command, "--timeout=300s"], None, 330)
        if rc:
            raise Unreachable(err.strip()[-200:])
        with connect(port) as base:
            return Reading("ok", evaluate(http_request(base), root))
    except Unreachable as e:
        raise labconfig.ConfigError(
            f"cannot read Flipt: {e}. Nothing was changed, and nothing stands in for it. "
            'See docs/runbooks/k8s.md, "Flipt"'
        ) from e


def reading(root: Path = labconfig.ROOT) -> Reading:
    """What Flipt holds, asked once per process (`forget()` asks again)."""
    with _lock:
        if root not in _cache:
            _cache[root] = fetch(root)
        return _cache[root]


def forget() -> None:
    with _lock:
        _cache.clear()


# ---- what Flipt's values mean ----


def _refuse(root: Path, group: str, key: str, why: str) -> labconfig.ConfigError:
    port = port_values(root)["host"].get("PORT_FLIPT")
    return labconfig.ConfigError(
        f"invalid value in Flipt, group {group}, flag {key}: {why}. Change it in the Flipt UI "
        f"(http://localhost:{port}, group switcher top left); if its sign-in is broken, through its API: "
        'docs/runbooks/k8s.md, "Flipt"'
    )


def stack_values(root: Path, found: Reading) -> dict[str, str]:
    """NAME -> value for each setting, flag and port where Flipt differs from the file, checked. Settings stay
    templates (`${CPORT_<NAME>}`)."""
    if not found.values:
        return {}
    settings, flags = labconfig.read_settings(root)
    ports = port_values(root)
    merged = ports["host"] | ports["container"]
    out = {}
    for group in read_groups(root):
        key = group["key"]
        for name in group.get("settings", []):
            value = found.values.get((key, name))
            if value is None:
                continue
            if name in flags:
                if value not in flags[name]["allowed"]:
                    raise _refuse(root, key, name, f"allowed are {', '.join(flags[name]['allowed'])}")
                if value != flags[name]["default"]:
                    out[name] = value
                continue
            # an earlier install seeded the file's value with its ports filled in
            if value in (settings[name], expand_ports(settings[name], merged)):
                continue
            if not value.strip() or not value.isprintable():
                raise _refuse(root, key, name, "it is empty or holds control characters")
            try:
                expand_ports(value, merged)
            except ValueError as e:
                raise _refuse(root, key, name, str(e)) from e
            out[name] = value
        if kind := group.get("ports"):
            for name, default in ports[kind].items():
                value = found.values.get((key, name), default)
                if value == default:
                    continue
                if kind == "container":
                    raise _refuse(root, key, name, f"the charts fix this container port at {default}")
                if not (value.isdecimal() and LOWEST <= int(value) <= HIGHEST):
                    raise _refuse(root, key, name, f"a host port is a number from {LOWEST} to {HIGHEST}")
                if int(value) in RESERVED:
                    raise _refuse(root, key, name, f"port {value} is reserved ({RESERVED[int(value)]})")
                out[name] = value
    return out


def check_duplicate_ports(root: Path, changed: Mapping[str, str], values: Mapping[str, str]) -> None:
    """Refuse a host port that Flipt moved onto the port of another one."""
    ports = port_values(root)
    group = next(g["key"] for g in read_groups(root) if g.get("ports") == "host")
    effective = {name: values.get(name) or default for name, default in ports["host"].items()}
    for name, value in changed.items():
        if name in ports["host"] and effective[name] == value:
            if twins := [other for other, port in effective.items() if port == value and other != name]:
                raise _refuse(root, group, name, f"port {value} is also the port of {', '.join(twins)}")


def budgets(root: Path, found: Reading | None = None) -> dict:
    """deploy/budgets.toml with Flipt's values, checked."""
    found = reading(root) if found is None else found
    declared_budgets = file_budgets(root)
    if not found.values:
        return declared_budgets
    out = copy.deepcopy(declared_budgets)
    changed = []
    for group in read_groups(root):
        table = group.get("budgets")
        if not table:
            continue
        for name, default in budget_values(declared_budgets, table).items():
            value = found.values.get((group["key"], name), default)
            if value == default:
                continue
            changed.append((group["key"], table, name))
            if table == "combination":
                profiles = [p.strip() for p in value.split(",")]
                if not set(profiles) <= set(out["profiles"]):
                    raise _refuse(root, group["key"], name, f"a list of {', '.join(out['profiles'])}")
                index = list(budget_values(declared_budgets, table)).index(name)
                out["combination"][index]["profiles"] = profiles
                continue
            node = out
            for part in table.split("."):
                node = node[part]
            whole = table == "k8s" and isinstance(node[name], int)
            try:
                number = int(value) if whole else float(value)
            except ValueError:
                number = -1
            if table in ("profiles", "k8s.requests") and name == "core" and 0 < number < node[name]:
                why = f"core runs Flipt, which must be able to start: at least {node[name]}"
                raise _refuse(root, group["key"], name, why)
            if not 0 < number < 1_000_000:
                raise _refuse(root, group["key"], name, f"a positive {'whole ' if whole else ''}number")
            node[name] = int(number) if number == int(number) else number
    for group, table, name in changed:
        if table in ("profiles", "k8s.requests") and out["k8s"]["requests"][name] > out["profiles"][name]:
            raise _refuse(root, group, name, f"the memory request quota of {name} is above its limit quota")
    return out


def differences(root: Path, found: Reading) -> list[str]:
    """What Flipt replaces in the files, one line each."""
    lines = []
    settings = labconfig.read_settings(root)[0]
    ports = port_values(root)
    for group, flags in declared(root):
        for name, flag in flags.items():
            value = found.values.get((group["key"], name), flag["default"])
            if name in settings and value == expand_ports(settings[name], ports["host"] | ports["container"]):
                continue
            if value != flag["default"]:
                lines.append(f"{group['key']}/{name} = {value} (file: {flag['default']})")
    return lines


# ---- writing ----


def _call(request: Request, method: str, path: str, body: dict | None = None, ok=(200,)) -> tuple[int, dict]:
    status, answer = request(method, path, body)
    if status not in ok:
        raise Unreachable(f"{method} {path}: HTTP {status} {answer.get('message', '')}")
    return status, answer


def set_value(request: Request, group: str, name: str, value: str) -> None:
    """Make `value` the value of the variant flag `name`, adding the variant if it is new and enabling the flag."""
    _, found = _call(request, "GET", f"{resources(group)}/flipt.core.Flag/{name}")
    resource = found["resource"]
    payload = resource["payload"]
    if value not in [v["key"] for v in payload["variants"]]:
        payload["variants"].append({"key": value, "name": value})
    payload["defaultVariant"] = value
    payload["enabled"] = True
    body = {"key": name, "payload": payload, "revision": found["revision"]}
    _call(request, "PUT", resources(group), body)
