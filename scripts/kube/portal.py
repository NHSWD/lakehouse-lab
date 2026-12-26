"""The overview page's files (ConfigMap `portal`): deploy/config/portal, with the catalogue of services.toml joined to
the host ports of deploy/ports.toml as services.json."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path

from .common import Refused

PAGES = ("index.html", "signout.html", "style.css", "fonts.css", "favicon.svg", "nginx.conf")
STATIC = (*PAGES, "app.js", "plant.js", "session.js", "signout.js")
ALWAYS = ("core", "governance")  # part of every profile set, so they are named only when nothing else is


def _entry(item: dict, ports: dict[str, dict[str, int]]) -> dict:
    """A service or endpoint with its host port numbers and the profiles that `make up` needs for it."""

    def port(name: str, profile: str) -> int:
        if profile not in ports:
            raise Refused(f"portal: unknown profile {profile!r}")
        if name not in ports[profile]:
            raise Refused(f"portal: no port {name!r} in profile {profile!r} of deploy/ports.toml")
        return ports[profile][name]

    out = dict(item, port=port(item["port"], item["profile"]))
    profiles = [item["profile"]]
    needs = []
    for need in item.get("needs", []):
        profile = next((p for p, table in ports.items() if need["port"] in table), "")
        if not profile:
            raise Refused(f"portal: unknown port {need['port']!r}")
        profiles.append(profile)
        needs.append(dict(need, port=port(need["port"], profile)))
    out["needs"] = needs
    out["profiles"] = sorted(set(profiles) - set(ALWAYS)) or sorted(set(profiles))
    return out


def _ports(root: Path, tables: dict | None) -> dict:
    """The host ports by profile: of `tables` (with overrides), else of ports.toml."""
    return (tables or tomllib.loads((root / "deploy" / "ports.toml").read_text()))["profiles"]


def catalogue(root: Path, tables: dict | None = None) -> dict:
    """services.toml joined with ports.toml; `Refused` on a port name or profile that ports.toml does not have."""
    cat = tomllib.loads((root / "deploy" / "config" / "portal" / "services.toml").read_text())
    ports = _ports(root, tables)
    return {
        "repo": cat["repo"],
        "plant": cat["plant"],
        "zones": cat["zone"],
        "fixtures": cat["fixture"],
        "planned": cat["planned"],
        "links": cat["link"],
        "services": [_entry(s, ports) for s in cat["service"]],
        "endpoints": [_entry(e, ports) for e in cat["endpoint"]],
        "docs": cat["doc"],
        "demos": cat["demo"],
    }


def signout_catalogue(root: Path, tables: dict | None = None) -> dict:
    """What signout.html needs and no more, because it is served without a session (ADR-0017): where Keycloak is, and
    the logout URL of every app, the overview page's own proxy included."""
    cat = tomllib.loads((root / "deploy" / "config" / "portal" / "services.toml").read_text())
    ports = _ports(root, tables)
    services = catalogue(root, tables)["services"]
    apps = [s for s in services if "logout" in s]
    apps.append(dict(cat["overview"], port=ports["core"][cat["overview"]["port"]]))
    keycloak = next(s for s in services if s["id"] == "keycloak")
    return {
        "services": [
            {"id": "keycloak", "port": keycloak["port"], "links": keycloak["links"][:1]},
            *({k: s[k] for k in ("name", "port", "logout", "client")} for s in apps),
        ]
    }


def portal_files(root: Path, tables: dict | None = None) -> dict[str, str]:
    """The data of the ConfigMap: file name -> text."""
    src = root / "deploy" / "config" / "portal"
    files = {name: (src / name).read_text() for name in STATIC}
    host = _ports(root, tables)["core"]["portal"]
    files["nginx.conf"] = files["nginx.conf"].replace("${PORT_PORTAL}", str(host))
    files["services.json"] = json.dumps(catalogue(root, tables), separators=(",", ":"))
    files["signout.json"] = json.dumps(signout_catalogue(root, tables), separators=(",", ":"))
    return files
