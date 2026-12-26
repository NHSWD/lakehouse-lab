"""The overview page (#430): its catalogue agrees with the ports, forwards, dashboards, variables and documents."""

from __future__ import annotations

import ast
import json
import re
import tomllib
from pathlib import Path

import pytest
import yaml

from ai.agent.personas import agent_personas
from scripts import labconfig
from scripts.kube import forward
from scripts.kube.common import Refused, ns
from scripts.kube.flipt import proxy_objects
from scripts.kube.forward import FORWARDS, forward_plan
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
        onward = {other["to"] for other in CATALOGUE["link"] if other["from"] == link["to"]}
        assert set(link.get("onward", [])) <= onward, link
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


def test_every_named_variable_and_the_realm_are_declared(tmp_path):
    env = labconfig.load(env_file=tmp_path / "none", environ={})
    declared = {*env, *labconfig.read_secrets(ROOT)}
    named = {v for item in LISTED for v in item.get("vars", [])}
    assert named and named <= declared, named - declared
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
    assert set(files) == {*STATIC, "services.json", "signout.json"}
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
    for name in ("index.html", "app.js", "plant.js", "session.js", "signout.html", "signout.js", "services.toml"):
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
    assert "listen 127.0.0.1:8081;" in conf  # the sign-in proxy holds the pod's port
    assert conf.count("listen ") == 2  # the other one is OpenMetadata's proxy
    assert "large_client_header_buffers 4 32k;" in conf
    csp = "default-src 'self'; connect-src 'self' http://localhost:*; font-src data:; frame-ancestors 'none'"
    assert f'add_header Content-Security-Policy "{csp}" always;' in conf
    assert 'add_header Cache-Control "no-cache" always;' in conf
    # the policy refuses inline scripts and styles
    for name in ("index.html", "signout.html"):
        assert not re.search(r"<style|\sstyle=|<script(?![^>]*\ssrc=)|\son[a-z]+=", (SRC / name).read_text()), name


def _realm() -> dict:
    return json.loads((ROOT / "deploy/config/keycloak/realm.json").read_text())


def test_sign_out_everywhere_and_keycloak_call_the_same_logout_urls():
    listed = {
        s["client"]: f"http://localhost:${{PORT_{s['port'].upper().replace('-', '_')}}}{s['logout']}"
        for s in [*CATALOGUE["service"], CATALOGUE["overview"]]
        if "logout" in s
    }
    front = {
        c["clientId"]: c["attributes"]["frontchannel.logout.url"]
        for c in _realm()["clients"]
        if c.get("frontchannelLogout")
    }
    assert listed == front
    proxies = {f"oauth2-proxy-{who}" for who in ("dagster", "flipt", "jupyter", "portal")}
    assert set(listed) == {"superset", "grafana", "chat", "openmetadata", *proxies}


def test_the_portal_client_is_public_with_pkce_and_only_the_portal_origin():
    client = next(c for c in _realm()["clients"] if c["clientId"] == "portal")
    origin = "http://localhost:${PORT_PORTAL}"
    assert client["publicClient"] and not client["directAccessGrantsEnabled"]
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["webOrigins"] == [origin]
    assert client["redirectUris"] == [f"{origin}/signout.html"]
    assert client["attributes"]["post.logout.redirect.uris"] == f"{origin}/signout.html"


def _proxy() -> tuple[dict, dict]:
    """The portal's sign-in proxy: its values.yaml container and its environment."""
    import yaml

    from scripts.kube.cluster import Cluster

    declared = dict.fromkeys(labconfig.read_secrets(ROOT), "")  # the objects need the names, not real values
    values = declared | labconfig.load(env_file=ROOT / ".env.example", environ={})
    objs = Cluster().profile_objects(["core", "governance"], values, ROOT / "deploy/config", lambda p: p.read_text())
    env = next(o for o in objs if o["metadata"]["name"] == "oauth2-proxy-portal-env")
    chart = yaml.safe_load((ROOT / "deploy/k8s/core/values.yaml").read_text())
    (sidecar,) = chart["workloads"]["portal"]["sidecars"]
    return sidecar, env["data"]


def test_without_a_session_only_the_signed_out_page_and_its_files_are_served():
    _, env = _proxy()
    method, pattern = env["OAUTH2_PROXY_SKIP_AUTH_ROUTES"].split("=", 1)
    assert method == "GET" and "," not in pattern
    open_files = {name for name in (*STATIC, "services.json", "signout.json") if re.search(pattern, f"/{name}")}
    page = (SRC / "signout.html").read_text()
    needed = {"signout.html", "signout.json", *re.findall(r'(?:src|href)="([\w.-]+\.(?:js|css|svg))"', page)}
    assert open_files == needed
    assert not re.search(pattern, "/") and not re.search(pattern, "/oauth2/userinfo")
    data = json.loads(portal_files(ROOT)["signout.json"])
    assert set(data) == {"services"}
    assert all(set(s) <= {"id", "name", "port", "links", "logout", "client"} for s in data["services"])


def test_every_persona_passes_the_portal_proxy_and_it_holds_the_pod_port():
    sidecar, env = _proxy()
    assert "OAUTH2_PROXY_ALLOWED_ROLES" not in env and env["OAUTH2_PROXY_SESSION_COOKIE_MINIMAL"] == "true"
    assert env["OAUTH2_PROXY_HTTP_ADDRESS"] == f"0.0.0.0:{PORTS['container']['portal']}"
    assert env["OAUTH2_PROXY_UPSTREAMS"] == "http://127.0.0.1:8081"
    assert sidecar["resources"]["limits"] == {"memory": "64Mi"}
    governance = (ROOT / "deploy/k8s/governance/values.yaml").read_text()
    assert f'tag: "{sidecar["image"].split(":", 1)[1]}"' in governance  # one oauth2-proxy version


def test_an_idle_session_lasts_as_long_as_the_session_and_the_proxy_cookies():
    realm = _realm()
    hours = 10
    assert realm["ssoSessionIdleTimeout"] == realm["ssoSessionMaxLifespan"] == hours * 3600
    assert f'"OAUTH2_PROXY_COOKIE_EXPIRE": "{hours}h"' in (ROOT / "scripts/kube/objects.py").read_text()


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


# ---- what each persona is shown (#447): the page's lists repeat what the apps enforce ----

REALM = json.loads((ROOT / "deploy/config/keycloak/realm.json").read_text())
PERSONAS = {
    u["username"]: set(u["realmRoles"])
    for u in REALM["users"]
    if u["username"] in {"data_engineer", "analyst", "regional_analyst", "data_scientist", "auditor", "business_user"}
}


def _objects() -> str:
    return (ROOT / "scripts/kube/objects.py").read_text()


def _chat_roles() -> set[str]:
    """cube.js and ai/agent/personas.py: the CUBE_SQL_PERSONAS, without data_engineer and the auditor."""
    env = labconfig.defaults()
    return {f"chat-{p}" for p in agent_personas(env)}


def flipt_proxy_roles() -> list[str]:
    declared = dict.fromkeys(labconfig.read_secrets(ROOT), "")
    values = declared | labconfig.load(env_file=ROOT / ".env.example", environ={})
    alpha = json.loads(proxy_objects(values)[1]["alpha.json"])
    return alpha["providers"][0]["keycloakConfig"]["roles"]


def _enforced() -> dict[str, dict]:
    """Per limited card, endpoint and dashboard link: the limit, read from the config of the app that enforces it."""
    grafana = next(line for line in _objects().split("\n") if "ROLE_ATTRIBUTE_PATH" in line)
    start = _objects().index(grafana)
    grafana_roles = set(re.findall(r"contains\(roles\[\*\], '([\w-]+)'\)", _objects()[start : start + 400]))
    (engineer,) = set(re.findall(r'"OAUTH2_PROXY_ALLOWED_ROLES": "([\w,-]+)"', _objects()))
    trino = (ROOT / "deploy/config/trino/config.properties").read_text()
    (refused,) = re.findall(r"user-mapping\.pattern=\(\?!(\w+)\$\)", trino)
    superset = (ROOT / "deploy/images/superset/superset_config.py").read_text()
    mapping = ast.literal_eval(re.search(r"^AUTH_ROLES_MAPPING = (\{.*?^\})", superset, re.M | re.S)[1])
    dashboard = lambda *names: {role for role, to in mapping.items() if set(to) & set(names)}  # noqa: E731
    polaris = {r["name"] for r in REALM["roles"]["realm"] if r["name"].startswith("polaris-")}
    # no sign-in of their own, so nothing to derive: the executive's choice is data_engineer (#447)
    no_login = ("spark", "prometheus", "seaweedfs-master", "seaweedfs-filer", "polaris-mgmt")
    assert {s["id"] for s in CATALOGUE["service"] if s["who"] == "no sign-in"} <= set(no_login)
    return {
        **{name: {"roles": {"data_engineer"}} for name in no_login},
        "chat": {"roles": _chat_roles()},
        # cube.js: the SQL API signs in every CUBE_SQL_PERSONAS persona; the chat's agent leaves data_engineer out
        "cube": {"roles": _chat_roles() | {"data_engineer"}},
        "flipt": {"roles": set(flipt_proxy_roles())},
        "jupyter": {"roles": set(engineer.split(","))},
        "dagster": {"roles": set(engineer.split(","))},
        "grafana": {"roles": grafana_roles},
        "polaris": {"roles": polaris},
        "polaris-api": {"roles": polaris},
        "trino": {"refused": {refused}},
        "trino-api": {"refused": {refused}},
        # import_assets.py: the audit dashboard is Audit's alone, and Audit reads no business data
        "/superset/dashboard/sales/": {"roles": dashboard("Builder", "Gamma")},
        "/superset/dashboard/funnel/": {"roles": dashboard("Builder", "Gamma")},
        "/superset/dashboard/audit/": {"roles": dashboard("Audit")},
    }


def _limits() -> dict[str, dict]:
    items = {i["id"]: i for i in LISTED} | {link["path"]: link for s in LISTED for link in s.get("links", [])}
    return {
        name: {k: set(item[k]) for k in ("roles", "refused") if k in item}
        for name, item in items.items()
        if "roles" in item or "refused" in item
    }


def test_the_page_limits_what_the_apps_limit_and_nothing_else():
    assert _limits() == _enforced()


def test_each_persona_is_shown_the_uis_it_can_get_into():
    def may(limit: dict, name: str) -> bool:
        return name not in limit.get("refused", ()) and ("roles" not in limit or bool(limit["roles"] & PERSONAS[name]))

    limits = _limits()
    hidden = {name: {i for i, limit in limits.items() if "/" not in i and not may(limit, name)} for name in PERSONAS}
    api = {"trino", "trino-api"}
    polaris = {"polaris", "polaris-api"}
    engineer = {"jupyter", "dagster", "spark", "prometheus", "seaweedfs-master", "seaweedfs-filer", "polaris-mgmt"}
    engineer |= {"flipt"}
    assert len(PERSONAS) == 6
    assert hidden == {
        "data_engineer": {"chat"},
        "analyst": engineer | polaris,
        "regional_analyst": engineer | polaris,
        "data_scientist": engineer,
        "auditor": engineer | polaris | {"chat", "cube"},
        "business_user": engineer | polaris | api | {"grafana"},
    }


def test_goods_in_closes_for_all_but_the_engineer_and_holds_no_ui():
    zones = {z["caption"]: z for z in CATALOGUE["zone"] if z.get("closes")}
    assert set(zones) == {"Goods in", "Storage and inventory"}

    def inside(zone: dict) -> set[str]:
        return {
            s["id"]
            for s in CATALOGUE["service"]
            if zone["x"] < s["x"] < zone["x"] + zone["w"] and zone["y"] < s["y"] < zone["y"] + zone["h"]
        }

    assert not inside(zones["Goods in"]) and zones["Goods in"]["roles"] == ["data_engineer"]
    assert inside(zones["Storage and inventory"]) == {"polaris", "seaweedfs-master"}
    assert {f["id"] for f in CATALOGUE["fixture"] if "roles" in f} == {"dlt", "rp"}


def _om_server() -> str:
    return portal_files(ROOT)["nginx.conf"].split("map $http_upgrade")[1]


def test_openmetadatas_host_port_goes_through_the_portal_proxy():
    """#450: its own logout cannot redirect and knows nothing of the other UIs, so the proxy adds that."""
    conf = _om_server()
    port = PORTS["container"]["om-proxy"]
    assert port == PORTS["profiles"]["governance"]["openmetadata"] and f"listen {port};" in conf
    assert f"openmetadata.{ns('governance')}.svc.cluster.local:{PORTS['container']['openmetadata']};" in conf
    plan = forward_plan(PORTS, ["core", "governance"])
    assert (ns("core"), "portal-openmetadata", port, port) in plan
    assert f"return 302 http://localhost:{PORTS['profiles']['core']['portal']}/signout.html;" in conf


def test_only_the_uis_own_logout_marks_the_next_sign_in_and_the_sweep_clears_storage_only():
    conf = _om_server()
    signout = conf.split("location = /_signout {")[1]
    assert "proxy_method POST;" in signout and "proxy_pass http://$om/api/v1/auth/logout;" in signout
    assert "om_marker" not in signout
    # "cookies" would clear every app on localhost
    assert re.findall(r"add_header Clear-Site-Data (.+?) always;", conf) == ["'\"storage\"'"]
    assert conf.count("add_header Set-Cookie $om_marker;") == 1
