"""Flipt (ADR-0018): the flags `make up` creates, the config of the server and of its sign-in proxy."""

import json
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.kube import flipt
from scripts.kube.common import Refused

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


def test_missing_flags_are_created_and_existing_ones_left_alone():
    sent = []

    def kubectl(*args, stdin):
        sent.append((args, json.loads(stdin)["key"]))
        if json.loads(stdin)["key"] == "OLD":
            raise Refused("kubectl exec: wget: server returned error: HTTP/1.1 409 Conflict")

    assert flipt.create_flags(kubectl, {"OLD": BOOL, "NEW": VARIANT}, "8080") == ["NEW"]
    assert [key for _, key in sent] == ["OLD", "NEW"]
    # the token stays in the pod's environment: it is in no argument
    assert all("$FLIPT_API_TOKEN" in " ".join(args) for args, _ in sent)


def test_any_other_refusal_stops_the_run():
    def kubectl(*args, stdin):
        raise Refused("kubectl exec: wget: server returned error: HTTP/1.1 401 Unauthorized")

    with pytest.raises(Refused, match="flag NEW: .*401"):
        flipt.create_flags(kubectl, {"NEW": BOOL}, "8080")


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
