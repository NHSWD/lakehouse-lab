"""Flipt (ADR-0018): the flags `make up` creates, the config of the server and of its sign-in proxy."""

import json
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest
import yaml

from scripts.kube import flipt
from scripts.kube.common import Refused
from scripts.kube.config import labconfig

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


def test_all_of_settings_and_budgets_is_declared_in_a_group_with_the_warning():
    groups = {group["key"]: found for group, found in flipt.declared(ROOT)}
    settings, flags = labconfig.read_settings(ROOT)
    budgets = tomllib.loads((ROOT / "deploy/budgets.toml").read_text())
    names = [name for found in groups.values() for name in found]
    sizing = len(budgets["k8s"]) - 1  # requests is a table of its own
    assert len(names) == len(settings) + len(flags) + len(budgets["profiles"]) + sizing + len(
        budgets["k8s"]["requests"]
    ) + len(budgets["combination"])
    assert all(
        f["about"].startswith("WARNING: changing this can break the running stack")
        and "nothing reads Flipt" in f["about"]
        for found in groups.values()
        for f in found.values()
    )
    assert groups["memory-limits"]["core"]["default"] == str(budgets["profiles"]["core"])
    assert groups["storage"]["S3_ENDPOINT"]["default"] == "http://seaweedfs-s3:8333"  # the port resolved
    assert groups["combinations"]["m4-full"]["default"] == "core,etl,governance,bi,obs"
    assert not set(names) & set(labconfig.secret_names(ROOT))


def test_a_name_without_a_group_stops_make_up(tmp_path):
    shutil.copytree(ROOT / "deploy", tmp_path / "deploy")
    shutil.copy(ROOT / ".env.example", tmp_path)
    path = tmp_path / "deploy/settings.toml"
    path.write_text(path.read_text().replace("[settings]\n", '[settings]\nNEW_ONE = "x"\n'))
    with pytest.raises(Refused, match="NEW_ONE"):
        flipt.declared(tmp_path)


def test_namespaces_come_first_and_only_new_flags_are_reported():
    sent = {}

    def kubectl(*args, stdin):
        sent["args"], sent["lines"] = args, [line.split("\t") for line in stdin.splitlines()]
        return "namespace:ai\nai/AI_LLM_PROVIDER\n"

    assert flipt.create_flags(kubectl, ROOT, "8080") == ["ai/AI_LLM_PROVIDER"]
    labels = [label for label, _, _ in sent["lines"]]
    assert labels[0] == "namespace:ai" and labels[1] == "ai/AI_LLM_PROVIDER"
    # the token stays in the pod's environment: it is in no argument
    assert "$FLIPT_API_TOKEN" in " ".join(sent["args"])


@pytest.mark.parametrize(("answer", "stops"), [("409 Conflict", False), ("401 Unauthorized", True)])
def test_the_create_script_leaves_an_existing_flag_and_stops_on_any_other_refusal(tmp_path, answer, stops):
    wget = tmp_path / "wget"
    wget.write_text(f"#!/bin/sh\necho 'wget: server returned error: HTTP/1.1 {answer}' >&2\nexit 1\n")
    wget.chmod(0o755)
    env = {"PATH": f"{tmp_path}:/bin:/usr/bin", "FLIPT_API_TOKEN": "tok"}
    script = flipt.CREATE.replace("/tmp/create.json", str(tmp_path / "create.json"))
    lines = "a\tu\t{}\nb\tu\t{}\n"
    ran = subprocess.run(["sh", "-c", script], input=lines, env=env, capture_output=True, text=True)
    assert ran.returncode == (1 if stops else 0) and not ran.stdout
    assert ("a: " in ran.stderr) is stops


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
