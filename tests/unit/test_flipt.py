"""Flipt (ADR-0018): the flags `make up` creates, the config of the server and of its sign-in proxy."""

import json
import shutil
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.kube import flipt
from scripts.kube.config import labconfig, labflipt

ROOT = Path(__file__).resolve().parents[2]
BOOL = {"about": "b", "default": "false", "allowed": ["false", "true"]}
VARIANT = {"about": "v", "default": "ollama", "allowed": ["ollama", "fake"]}


def test_a_false_true_flag_is_boolean_and_any_other_a_variant():
    assert flipt.flag_resource("B", BOOL)["payload"]["type"] == "BOOLEAN_FLAG_TYPE"
    assert flipt.flag_resource("B", BOOL)["payload"]["enabled"] is False
    assert flipt.flag_resource("B", BOOL | {"default": "true"})["payload"]["enabled"] is True
    variant = flipt.flag_resource("V", VARIANT)["payload"]
    assert variant["type"] == "VARIANT_FLAG_TYPE" and variant["defaultVariant"] == "ollama"
    assert [v["key"] for v in variant["variants"]] == ["ollama", "fake"]


def test_all_of_settings_ports_and_budgets_is_declared_in_a_group_with_the_warning():
    groups = {group["key"]: found for group, found in flipt.declared(ROOT)}
    settings, flags = labconfig.read_settings(ROOT)
    budgets = tomllib.loads((ROOT / "deploy/budgets.toml").read_text())
    ports = labflipt.port_values(ROOT)
    names = [name for found in groups.values() for name in found]
    sizing = len(budgets["k8s"]) - 1  # requests is a table of its own
    assert len(names) == len(settings) + len(flags) + len(ports["host"]) + len(ports["container"]) + len(
        budgets["profiles"]
    ) + sizing + len(budgets["k8s"]["requests"]) + len(budgets["combination"])
    for found in groups.values():
        for flag in found.values():
            assert flag["about"].startswith("WARNING: changing this can break the running stack")
            assert "A change here takes effect" in flag["about"] and "nothing reads" not in flag["about"]
    assert "with the next chat question" in groups["ai"]["LANGSMITH_TRACING"]["about"]
    assert groups["memory-limits"]["core"]["default"] == str(budgets["profiles"]["core"])
    assert groups["storage"]["S3_ENDPOINT"]["default"] == "http://seaweedfs-s3:${CPORT_SEAWEEDFS_S3}"
    assert groups["host-ports"]["PORT_FLIPT"]["default"] == ports["host"]["PORT_FLIPT"]
    assert groups["combinations"]["m4-full"]["default"] == "core,etl,governance,bi,obs"
    assert not set(names) & set(labconfig.secret_names(ROOT))


def test_an_env_file_port_seeds_its_flag():
    groups = {group["key"]: found for group, found in flipt.declared(ROOT, {"PORT_TRINO": "9000"})}
    assert groups["host-ports"]["PORT_TRINO"]["default"] == "9000"


def test_a_name_without_a_group_stops_make_up(tmp_path):
    shutil.copytree(ROOT / "deploy", tmp_path / "deploy")
    path = tmp_path / "deploy/settings.toml"
    path.write_text(path.read_text().replace("[settings]\n", '[settings]\nNEW_ONE = "x"\n'))
    with pytest.raises(ValueError, match="NEW_ONE"):
        flipt.declared(tmp_path)


class FakeFlipt:
    """The management and evaluation API, as far as labflipt uses it."""

    def __init__(self):
        self.flags: dict[tuple[str, str], dict] = {}
        self.writes: list[tuple[str, str]] = []

    def request(self, method, path, body=None, headers=None):
        parts = path.split("/")
        if method == "POST" and path == labflipt.NAMESPACES:
            return 200, {}
        if path == "/ofrep/v1/evaluate/flags":
            namespace = headers["X-Flipt-Namespace"]
            found = [
                {"key": name, "value": p["enabled"] if p["type"] == "BOOLEAN_FLAG_TYPE" else p["defaultVariant"]}
                for (ns, name), p in self.flags.items()
                if ns == namespace
            ]
            return (200, {"flags": found}) if found else (404, {})
        namespace = parts[6]
        if method == "GET":
            payload = self.flags[namespace, parts[-1]]
            return 200, {"resource": {"payload": json.loads(json.dumps(payload))}, "revision": "r"}
        if method == "POST" and (namespace, body["key"]) in self.flags:
            return 409, {}
        self.flags[namespace, body["key"]] = body["payload"]
        self.writes.append((method, body["key"]))
        return 200, {}


def test_only_missing_flags_are_created_and_an_old_description_is_replaced_without_the_value():
    fake = FakeFlipt()
    assert "ai/AI_LLM_PROVIDER" in flipt.create_flags(fake.request, ROOT)
    held = fake.flags["ai", "AI_LLM_PROVIDER"]
    held |= {"defaultVariant": "fake", "description": "old text"}
    fake.writes.clear()
    assert flipt.create_flags(fake.request, ROOT) == []
    assert fake.writes == [("PUT", "AI_LLM_PROVIDER")]
    held = fake.flags["ai", "AI_LLM_PROVIDER"]
    assert held["defaultVariant"] == "fake" and held["description"].startswith("WARNING")


def test_any_other_refusal_stops():
    with pytest.raises(labflipt.Unreachable, match="HTTP 401"):
        flipt.create_flags(lambda *a, **k: (401, {}), ROOT)


def test_server_config_keeps_telemetry_off_and_protects_all_but_evaluation():
    conf = yaml.safe_load((ROOT / "deploy/config/flipt/config.yml").read_text())
    assert conf["meta"] == {"telemetry_enabled": False, "check_for_updates": False}
    auth = conf["authentication"]
    assert auth["required"] and auth["exclude"] == {"evaluation": True, "ofrep": True}
    assert auth["session"]["csrf"]["key"]  # without it another website can change a flag through the proxy
    assert auth["methods"]["token"]["storage"]["tokens"]["lab"]["credential"] == "${env:FLIPT_API_TOKEN}"


def test_the_proxy_admits_data_engineer_only_and_adds_the_token():
    ports = tomllib.loads((ROOT / "deploy/ports.toml").read_text())["container"]
    values = {
        "KEYCLOAK_REALM": "lakehouse",
        "PORT_KEYCLOAK": "8085",
        "PORT_FLIPT": "8060",
        "CPORT_KEYCLOAK": "8080",
        "CPORT_FLIPT": str(ports["flipt"]),
        "CPORT_OAUTH2_PROXY": "4180",
        "FLIPT_API_TOKEN": "tok",
        "KEYCLOAK_CLIENT_FLIPT_PROXY_SECRET": "client",
        "OAUTH2_PROXY_FLIPT_COOKIE_SECRET": "cookie",
    }
    env, secret = flipt.proxy_objects(values)
    alpha = json.loads(secret["alpha.json"])
    (provider,) = alpha["providers"]
    assert provider["keycloakConfig"] == {"roles": ["data_engineer"]}
    (header,) = alpha["injectRequestHeaders"]
    assert header == {"name": "Authorization", "values": [{"secretSource": {"value": "Bearer tok"}}]}
    assert not any(v in ("tok", "client", "cookie") for v in env.values())
    assert env["OAUTH2_PROXY_REDIRECT_URL"] == "http://localhost:8060/oauth2/callback"
