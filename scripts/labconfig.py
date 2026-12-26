"""Ports, settings, flags and secret names, each declared once in deploy/ and overridden by `.env` and the shell.

The files are ports.toml, settings.toml and secrets.toml.

`load()` is the one way to read the configuration. Stdlib only.
"""

from __future__ import annotations

import os
import re
import sys
import tomllib
from collections.abc import Mapping
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # `python3 -I` leaves the script's directory off sys.path

from gen_env import expand_ports, load_ports, port_var, read_values  # noqa: E402
from kube.render import derived_env  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
PORT_NAME = re.compile(r"^C?PORT_[A-Z0-9_]+$")  # an old line of a port that ports.toml no longer has is not refused
KINDS = ("password", "id", "fernet", "cookie", "user-supplied")  # of deploy/secrets.toml
# field -> default in deploy/secrets.toml; None: required
SECRET_FIELDS = {
    "kind": None,
    "about": None,
    "add_to_existing": False,
    "public": False,
    "new_env": True,
}  # None: needed
# names an `.env` may hold that no file of deploy/ declares; none is a secret
OPTIONAL = (
    "CUBE_URL",
    "LANGCHAIN_TRACING",
    "LANGCHAIN_TRACING_V2",
    "LANGSMITH_ENDPOINT",
    "LANGSMITH_PROJECT",
    "OPENMETADATA_ADMIN_EMAIL",  # no longer used, still in older files
)


class ConfigError(ValueError):
    """The message names the file (or the shell) at fault and never holds a value."""


def env_path(root: Path = ROOT) -> Path:
    return Path(os.environ.get("LAKEHOUSE_ENV_FILE") or root / ".env")


def read_settings(root: Path) -> tuple[dict[str, str], dict[str, dict]]:
    """([settings], [flags]) of deploy/settings.toml."""
    path = root / "deploy" / "settings.toml"
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    if unknown := sorted(set(data) - {"settings", "flags"}):
        raise ConfigError(f"{path}: unknown table(s): {', '.join(unknown)}")
    settings, flags = data.get("settings", {}), data.get("flags", {})
    for name, value in settings.items():
        if not NAME.match(name) or PORT_NAME.match(name) or not isinstance(value, str):
            raise ConfigError(f"{path}: [settings] {name} must be a string under a variable name that is not a port")
    for name, flag in flags.items():
        if not NAME.match(name) or name in settings or set(flag) != {"default", "allowed", "about"}:
            raise ConfigError(
                f"{path}: [flags.{name}] needs exactly default, allowed and about, and no [settings] twin"
            )
        if flag["default"] not in flag["allowed"]:
            raise ConfigError(f"{path}: [flags.{name}] default is not in allowed")
    return settings, flags


def read_secrets(root: Path = ROOT) -> dict[str, dict]:
    """Name -> entry of deploy/secrets.toml, optional fields filled in. A refusal names fields, never their content."""
    path = root / "deploy" / "secrets.toml"
    try:
        data = tomllib.loads(path.read_text())
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e
    entries = data.get("secrets")
    if set(data) != {"secrets"} or not isinstance(entries, dict):
        raise ConfigError(f"{path}: needs exactly one table, [secrets]")
    settings, flags = read_settings(root)
    out = {}
    for name, entry in entries.items():
        if not NAME.match(name) or PORT_NAME.match(name) or name in settings or name in flags:
            raise ConfigError(f"{path}: {name} must be a variable name that is no port, setting or flag")
        if not isinstance(entry, dict) or not set(entry) <= set(SECRET_FIELDS):
            raise ConfigError(f"{path}: {name} may hold only {', '.join(SECRET_FIELDS)}")
        full = SECRET_FIELDS | entry
        if full["kind"] not in KINDS:
            raise ConfigError(f"{path}: {name} needs a kind out of {', '.join(KINDS)}")
        if not isinstance(full["about"], str) or not full["about"].strip():
            raise ConfigError(f"{path}: {name} needs an about text")
        if not all(type(full[k]) is bool for k, default in SECRET_FIELDS.items() if default is not None):
            raise ConfigError(f"{path}: {name}: add_to_existing, public and new_env are true or false")
        if full["kind"] == "user-supplied" and full["add_to_existing"]:
            raise ConfigError(f"{path}: {name} is user-supplied, so it cannot be add_to_existing")
        out[name] = full
    return out


def secret_names(root: Path = ROOT) -> set[str]:
    """The names whose values are confidential: they go to Kubernetes Secrets, never to a ConfigMap."""
    return {name for name, entry in read_secrets(root).items() if not entry["public"]}


def _ports(root: Path) -> dict[str, str]:
    path = root / "deploy" / "ports.toml"
    try:
        return {name: str(port) for name, port in load_ports(path).items()}
    except (OSError, ValueError) as e:
        raise ConfigError(f"{path}: {e}") from e


def defaults(
    root: Path = ROOT, ports: Mapping[str, str] | None = None, replaced: Mapping[str, str] | None = None
) -> dict[str, str]:
    """Ports, settings and flag defaults; `ports` replaces port values before `${CPORT_<NAME>}` is expanded, and
    `replaced` setting templates."""
    merged = _ports(root) | dict(ports or {})
    settings, flags = read_settings(root)
    settings |= {name: value for name, value in (replaced or {}).items() if name in settings}
    try:
        expanded = {name: expand_ports(value, merged) for name, value in settings.items()}
    except ValueError as e:
        raise ConfigError(f"{root / 'deploy' / 'settings.toml'}: {e}") from e
    return merged | expanded | {name: flag["default"] for name, flag in flags.items()}


def overrides(root: Path = ROOT, env_file: Path | None = None, environ: Mapping[str, str] | None = None) -> dict:
    """What `.env` (if it exists) and then the shell replace, checked.

    The shell only overrides what is declared here (ports, settings, flags): a secret or API key that happens to be
    exported must not reach the cluster. Empty values of declared names count as unset.
    """
    env_file = Path(env_file) if env_file is not None else env_path(root)
    environ = os.environ if environ is None else environ
    declared = defaults(root)
    known = {*declared, *read_secrets(root), *OPTIONAL}
    known |= set(derived_env(declared))
    values = read_values(env_file.read_text()) if env_file.exists() else {}
    if unknown := sorted(n for n in values if n not in known and not PORT_NAME.match(n)):
        raise ConfigError(f"{env_file}: unknown name(s): {', '.join(unknown)}")
    flags = read_settings(root)[1]
    refuse_live_flags(env_file, values, flags, declared)
    out = {name: v for name, v in values.items() if v or name not in declared}
    source = {name: str(env_file) for name in out}
    for name in declared:
        if environ.get(name):
            out[name], source[name] = environ[name], "the shell environment"
    for name, value in out.items():
        if PORT_NAME.match(name) and value and not (value.isdecimal() and 1 <= int(value) <= 65535):
            raise ConfigError(f"invalid {name} in {source[name]}: not a port number")
        if name in flags and value.lower() not in flags[name]["allowed"]:
            raise ConfigError(f"invalid {name} in {source[name]}: allowed are {', '.join(flags[name]['allowed'])}")
    return out


def refuse_live_flags(env_file: Path, values: Mapping[str, str], flags: Mapping, declared: Mapping) -> None:
    """The flags the services read from Flipt are no longer set in the env file (ADR-0018)."""
    held = [n for n in labflipt().LIVE if n in values]
    if not held:
        return
    lines = env_file.read_text().splitlines()
    where = []
    for name in held:
        numbers = [str(i) for i, line in enumerate(lines, 1) if line.split("=")[0].strip().endswith(name)]
        note = " (it holds the default, so nothing is lost)" if values[name] in ("", declared.get(name)) else ""
        where.append(f"remove {name} from line {', '.join(numbers)}{note}")
    raise ConfigError(
        f"{env_file}: flags are changed in the Flipt UI (http://localhost:{declared['PORT_FLIPT']}, group switcher "
        f"top left), no longer in this file: {'; '.join(where)}"
    )


def labflipt():
    import labflipt as module  # it imports this module, so not at the top

    return module


def load(
    root: Path = ROOT,
    env_file: Path | None = None,
    environ: Mapping[str, str] | None = None,
    derived: bool = True,
    flipt: bool = True,
) -> dict[str, str]:
    """Name -> value: ports and settings of deploy/, then Flipt, `.env` and the shell, plus the values derived from the
    result. The three flags the services read from Flipt are here only when the env file or the shell sets them."""
    over = overrides(root, env_file, environ)
    stored = {}
    if flipt:
        module = labflipt()
        stored = module.stack_values(root, module.reading(root))
    live = labflipt().LIVE
    stored = {n: v for n, v in stored.items() if n not in live}
    given = {name: v for name, v in (stored | over).items() if v}
    ports = {name: v for name, v in given.items() if PORT_NAME.match(name)}
    base = defaults(root, ports, stored)
    for name in live:
        base.pop(name, None)
    values = base | ports | over
    if stored:
        labflipt().check_duplicate_ports(root, stored, values)
    if derived:
        for name, value in derived_env(values).items():
            values.setdefault(name, value)
    return values


def port_tables(root: Path, values: Mapping[str, str]) -> dict:
    """deploy/ports.toml with the host and container ports that `values` overrides."""
    data = tomllib.loads((root / "deploy" / "ports.toml").read_text())
    for table in data.get("profiles", {}).values():
        for name, port in table.items():
            table[name] = int(values.get(port_var(name)) or port)
    for name, port in data.get("container", {}).items():
        data["container"][name] = int(values.get(port_var(name, "CPORT_")) or port)
    return data
