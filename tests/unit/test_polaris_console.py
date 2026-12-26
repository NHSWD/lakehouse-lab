"""The Polaris Console (#432, ADR-0016): its runtime files, and the role mapping in Keycloak, Polaris and the charts."""

import json
import re
import tomllib
from pathlib import Path

import yaml

from scripts.kube.console import console_files

ROOT = Path(__file__).resolve().parents[2]
PORTS = tomllib.loads((ROOT / "deploy" / "ports.toml").read_text())
REALM = json.loads(re.sub(r"\$\{(\w+)\}", r"\1", (ROOT / "deploy" / "config" / "keycloak" / "realm.json").read_text()))
VALUES = {
    "KEYCLOAK_REALM": "realm",
    "POLARIS_REALM": "POLARIS",
    "PORT_KEYCLOAK": "1",
    "PORT_POLARIS_CONSOLE": "2",
    "PORT_PORTAL": "4",
    "POLARIS_URL": "http://catalog:3",
}


def test_the_configmap_points_the_browser_at_keycloak_and_nginx_at_polaris():
    files = console_files(ROOT, VALUES)
    config = json.loads(files["config.js"].removeprefix("window.APP_CONFIG = ").removesuffix(";\n"))
    assert config["VITE_OIDC_ISSUER_URL"] == "http://localhost:1/realms/realm"
    assert config["VITE_OIDC_REDIRECT_URI"] == "http://localhost:2/auth/callback"
    assert config["VITE_SIGNOUT_URL"] == "http://localhost:4/signout.html"
    assert "VITE_POLARIS_API_URL" not in config  # the console asks its own origin, so Polaris needs no CORS
    assert "proxy_pass http://catalog:3/api/;" in files["nginx.conf"]
    assert "connect-src 'self' http://localhost:1;" in files["nginx.conf"]
    assert f"listen {PORTS['container']['polaris-console']};" in files["nginx.conf"]


def test_the_console_proxy_refuses_client_credential_sign_in():
    conf = console_files(ROOT, VALUES)["nginx.conf"]
    (blocked,) = re.findall(r'location ~ "(\S+)" \{ return 404; \}', conf)
    # nginx matches the decoded path with repeated slashes merged, so these are what the spellings become there
    for path in ("oauth/tokens", "oauth/tokens/", "oauth/tokens;a=b", "oauth;a=b/tokens", "oauth"):
        assert re.search(blocked, f"/api/catalog/v1/{path}"), path
    assert not re.search(blocked, "/api/catalog/v1/lakehouse/namespaces/gold/tables/oauth_events")
    assert "proxy_pass http://catalog:3/api/;" in conf  # forwards the path it matched, not the client's spelling


def test_only_the_console_client_carries_the_audience_polaris_accepts():
    core = yaml.safe_load((ROOT / "deploy" / "k8s" / "core" / "values.yaml").read_text())["polaris"]
    audience = core["advancedConfig"]["quarkus.oidc.token.audience"]
    with_audience = [
        c["clientId"]
        for c in REALM["clients"]
        if any(m["config"].get("included.custom.audience") == audience for m in c.get("protocolMappers", []))
    ]
    assert with_audience == ["polaris-console"]
    (client,) = [c for c in REALM["clients"] if c["clientId"] == "polaris-console"]
    assert client["publicClient"] and "secret" not in client and not client["directAccessGrantsEnabled"]
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert core["authentication"]["type"] == "mixed"  # the pipelines keep Polaris's own tokens


def test_every_polaris_realm_role_names_a_principal_role_that_catalog_init_grants_to_the_same_user():
    script = (ROOT / "deploy" / "config" / "polaris" / "catalog-init.sh").read_text()
    held = {
        u["username"]: [r.removeprefix("polaris-") for r in u.get("realmRoles", []) if r.startswith("polaris-")]
        for u in REALM["users"]
    }
    assert {u: r for u, r in held.items() if r} == {
        "data_engineer": ["service_admin"],
        "data_scientist": ["data_scientist_role"],
    }
    assert 'principals/data_engineer/principal-roles \'{"principalRole":{"name":"service_admin"}}\'' in script
    assert 'principals/$DS/principal-roles \'{"principalRole":{"name":"data_scientist_role"}}\'' in script
