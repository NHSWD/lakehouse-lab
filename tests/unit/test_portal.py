"""The overview page (#430): its catalogue agrees with the ports, forwards, dashboards, variables and documents."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.kube import forward
from scripts.kube.common import Refused
from scripts.kube.forward import FORWARDS
from scripts.kube.portal import STATIC, catalogue, portal_files

ROOT = Path(__file__).resolve().parents[2]
SRC = ROOT / "deploy" / "config" / "portal"
CATALOGUE = tomllib.loads((SRC / "services.toml").read_text())
PORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())
LISTED = CATALOGUE["service"] + CATALOGUE["endpoint"]


def _service(name: str) -> dict:
    return next(s for s in CATALOGUE["service"] if s["id"] == name)


def test_every_port_name_is_forwarded_in_the_same_profile():
    for item in LISTED:
        assert item["port"] in FORWARDS, item["id"]
        assert FORWARDS[item["port"]][0] == item["profile"], item["id"]
        for need in item.get("needs", []):
            assert need["port"] in FORWARDS, item["id"]


def test_every_forward_is_listed_or_has_a_reason_not_to_be():
    listed = {item["port"] for item in LISTED}
    hidden = CATALOGUE["not_shown"]
    assert not listed & set(hidden)
    assert listed | set(hidden) == set(FORWARDS)
    assert all(reason.strip() for reason in hidden.values())


def test_ids_are_unique_and_every_machine_stands_inside_the_plant():
    ids = [x["id"] for x in LISTED + CATALOGUE["fixture"]]
    assert len(ids) == len(set(ids))
    plant = CATALOGUE["plant"]
    for m in CATALOGUE["service"] + CATALOGUE["fixture"] + CATALOGUE["planned"]:
        assert 0 < m["x"] < plant["width"] and 0 < m["y"] < plant["height"], m["name"]
    assert all(s["short"] and s["who"] for s in CATALOGUE["service"])


def test_every_line_carries_data_between_known_machines():
    known = {m["id"] for m in CATALOGUE["service"] + CATALOGUE["fixture"]}
    for link in CATALOGUE["link"]:
        assert {link["from"], link["to"]} <= known, link
        assert len(link["path"]) > 1, link
    tones = (ROOT / "deploy/config/portal/plant.js").read_text().split("const TONES = {")[1].split("}")[0]
    for part in [*CATALOGUE["link"], *CATALOGUE["zone"], *CATALOGUE["service"], *CATALOGUE["fixture"]]:
        assert f'{part["tone"]}: "#' in tones, part
    services = {s["id"] for s in CATALOGUE["service"]}
    assert {z["of"] for z in CATALOGUE["zone"] if "of" in z} <= services


def test_superset_dashboard_links_match_the_assets():
    files = (ROOT / "deploy/config/superset/assets/dashboards").glob("*.yaml")
    slugs = {yaml.safe_load(f.read_text())["slug"] for f in files}
    assert {link["path"] for link in _service("superset")["links"]} == {f"/superset/dashboard/{s}/" for s in slugs}


def test_grafana_dashboard_links_match_the_dashboards():
    files = [*(ROOT / "deploy/config/grafana/dashboards").glob("*.json")]
    files += (ROOT / "deploy/k8s/obs/dashboards").glob("*.json")
    uids = {json.loads(f.read_text())["uid"] for f in files}
    assert {link["path"] for link in _service("grafana")["links"]} == {f"/d/{uid}" for uid in uids}


def test_every_named_variable_and_the_realm_are_in_the_env_example():
    env = dict(re.findall(r"^([A-Z0-9_]+)=(.*)$", (ROOT / ".env.example").read_text(), re.M))
    named = {v for item in LISTED for v in item.get("vars", [])}
    assert named and named <= set(env), named - set(env)
    (account,) = [link["path"] for link in _service("keycloak")["links"]]
    assert account == f"/realms/{env['KEYCLOAK_REALM']}/account/"


def test_documents_and_make_commands_exist():
    for doc in CATALOGUE["doc"]:
        assert (ROOT / doc["path"]).is_file(), doc["path"]
    makefile = (ROOT / "Makefile").read_text()
    commands = [d["command"] for d in CATALOGUE["demo"]] + [s["command"] for s in LISTED if "command" in s]
    for command in commands:
        assert re.search(rf"^{command.removeprefix('make ')}:", makefile, re.M), command


def test_the_configmap_holds_the_page_and_the_catalogue_with_the_host_ports():
    files = portal_files(ROOT)
    assert set(files) == {*STATIC, "services.json"}
    assert sum(len(text.encode()) for text in files.values()) < 700 * 1024
    data = json.loads(files["services.json"])
    host = {name: port for table in PORTS["profiles"].values() for name, port in table.items()}
    for source, item in zip(LISTED, data["services"] + data["endpoints"], strict=True):
        assert item["port"] == host[source["port"]], item["id"]
        assert [n["port"] for n in item["needs"]] == [host[n["port"]] for n in source.get("needs", [])]
    profiles = {item["id"]: item["profiles"] for item in data["services"]}
    assert profiles["dagster"] == profiles["jupyter"] == ["etl"]  # the proxy is in governance, the server in etl
    assert profiles["keycloak"] == ["governance"] and profiles["trino"] == ["core"]


def test_no_port_number_is_written_in_the_page_or_the_catalogue():
    numbers = {str(p) for table in PORTS["profiles"].values() for p in table.values()}
    for name in ("index.html", "app.js", "plant.js", "services.toml"):
        assert not numbers & set(re.findall(r"(?<![\w.#])\d{4,5}(?![\w.%])", (SRC / name).read_text())) - {"4000"}


@pytest.mark.parametrize(
    ("change", "message"),
    [
        (('port = "superset"', 'port = "nothing"'), "no port 'nothing'"),
        (('profile = "bi"', 'profile = "nowhere"'), "unknown profile 'nowhere'"),
        (('port = "jupyterlab", probe', 'port = "nothing", probe'), "unknown port 'nothing'"),
    ],
)
def test_an_unknown_port_or_profile_is_refused(tmp_path, change, message):
    target = tmp_path / "deploy" / "config" / "portal"
    target.mkdir(parents=True)
    (tmp_path / "deploy" / "ports.toml").write_text((ROOT / "deploy" / "ports.toml").read_text())
    (target / "services.toml").write_text((SRC / "services.toml").read_text().replace(*change, 1))
    with pytest.raises(Refused, match=message):
        catalogue(tmp_path)


def test_nginx_serves_the_container_port_with_the_security_headers():
    conf = (SRC / "nginx.conf").read_text()
    assert f"listen {PORTS['container']['portal']};" in conf
    assert "large_client_header_buffers 4 32k;" in conf
    csp = "default-src 'self'; connect-src 'self' http://localhost:*; font-src data:"
    assert f'add_header Content-Security-Policy "{csp}" always;' in conf
    assert 'add_header Cache-Control "no-cache" always;' in conf
    # the policy refuses inline scripts and styles
    html = (SRC / "index.html").read_text()
    assert not re.search(r"<style|\sstyle=|<script(?![^>]*\ssrc=)|\son[a-z]+=", html)


def test_a_changed_page_replaces_the_pod():
    spec = {"volumes": [{"name": "files", "configMap": {"name": "portal"}}]}
    from scripts.kube.cluster import volume_sources

    assert list(volume_sources(spec)) == ["ConfigMap/portal"]


def test_forward_names_the_overview_page_last(monkeypatch, capsys):
    class Proc:
        def terminate(self):
            pass

    class Cluster:
        def guard(self):
            pass

    plan = [("lakehouse-core", "portal", 1, 2, Proc()), ("lakehouse-core", "trino", 3, 4, Proc())]
    monkeypatch.setattr(forward, "start", lambda c, profiles: plan)
    monkeypatch.setattr(forward, "keep_up", lambda procs: None)
    assert forward.forward(Cluster(), ["core"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "Overview: http://localhost:1"
