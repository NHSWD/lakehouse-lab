"""Images, port forwards, the command runner and the smaller commands of the K8s driver (scripts/kube/)."""

import base64
import json
import socket
import sys
from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import k8s  # noqa: E402
from kube import common, forward  # noqa: E402

CORE_TAG = next(tag for tag, (_, _, profile) in k8s.IMAGES.items() if profile == "core")


def cluster(tmp_path, answer=lambda argv: (0, "", "")):
    """A Cluster on a copy of the budgets in tmp_path that records the commands instead of running them."""
    (tmp_path / "deploy").mkdir(exist_ok=True)
    for name in ("budgets.toml", "ports.toml", "settings.toml", "secrets.toml"):
        (tmp_path / "deploy" / name).write_text((ROOT / "deploy" / name).read_text())
    calls = []

    def runner(argv, stdin, timeout):
        calls.append(list(argv))
        return answer(list(argv))

    return k8s.Cluster(runner=runner, root=tmp_path), calls


def docker(image_id: str, in_node: bool):
    def answer(argv):
        if argv[1:3] == ["image", "inspect"]:
            return 0, image_id + "\n", ""
        if argv[0] == "minikube" and argv[-2:] == ["image", "ls"]:
            return 0, f"docker.io/{CORE_TAG}\n" if in_node else "", ""
        return 0, "", ""

    return answer


def loads(calls) -> list:
    return [c[-1] for c in calls if c[-3:-1] == ["image", "load"]]


def record(loaded: str = "") -> dict:
    """A cluster's record with CORE_TAG loaded as `loaded` and pods started with it, or an empty one."""
    if not loaded:
        return {"env": {}, "images": {}, "loaded": {}}
    return {"env": {}, "images": {"lakehouse-core": {CORE_TAG: loaded}}, "loaded": {CORE_TAG: loaded}}


@pytest.fixture
def one_core_image(monkeypatch):
    for tag, (_, _, profile) in list(k8s.IMAGES.items()):
        if profile == "core" and tag != CORE_TAG:
            monkeypatch.delitem(k8s.IMAGES, tag)


@pytest.mark.usefixtures("one_core_image")
def test_a_new_image_is_loaded_and_recorded(tmp_path):
    c, calls = cluster(tmp_path, docker("sha256:a", in_node=False))
    seen = record()
    assert c.sync_images(["core"], seen) == {CORE_TAG: "sha256:a"}
    assert loads(calls) == [CORE_TAG] and seen["loaded"] == {CORE_TAG: "sha256:a"}


@pytest.mark.parametrize(
    "image_id,in_node,loaded", [("sha256:a", True, False), ("sha256:a", False, True), ("sha256:b", True, True)]
)
def test_an_image_is_loaded_again_when_rebuilt_or_missing(one_core_image, tmp_path, image_id, in_node, loaded):
    """A load also forgets what pods were started with that tag, so `up` replaces them."""
    c, calls = cluster(tmp_path, docker(image_id, in_node))
    seen = record("sha256:a")
    c.sync_images(["core"], seen)
    assert bool(loads(calls)) == loaded
    assert seen["images"]["lakehouse-core"] == ({} if loaded else {CORE_TAG: "sha256:a"})


def test_a_failed_load_leaves_no_record_of_the_image(tmp_path):
    def answer(argv):
        return (1, "", "no space left") if "load" in argv else docker("sha256:b", in_node=True)(argv)

    c, calls = cluster(tmp_path, answer)
    seen = record("sha256:a")
    with pytest.raises(k8s.Refused, match="no space left"):
        c.sync_images(["core"], seen)
    assert seen == {"env": {}, "images": {"lakehouse-core": {}}, "loaded": {}}
    assert any("apply" in call for call in calls), "the cluster's record must be updated before the load"


def test_a_failed_build_is_refused_and_nothing_is_recorded(tmp_path):
    c, calls = cluster(tmp_path, lambda argv: (1, "", "no space left"))
    with pytest.raises(k8s.Refused, match="no space left"):
        c.sync_images(["core"], record())
    assert not loads(calls) and not any("apply" in call for call in calls)


def test_the_runner_reports_a_missing_tool_and_a_timeout():
    assert common.run(["lakehouse-no-such-tool"])[::2] == (127, "lakehouse-no-such-tool: not installed")
    rc, _, err = common.run([sys.executable, "-c", "import time; time.sleep(30)"], timeout=1)
    assert rc == 124 and "timed out" in err
    assert common.run([sys.executable, "-c", "print(input())"], "hi\n")[:2] == (0, "hi\n")


@pytest.mark.parametrize("tool", ["kubectl", "helm", "minikube"])
def test_a_failing_command_raises_with_its_error(tmp_path, tool):
    c, _ = cluster(tmp_path, lambda argv: (1, "", "boom"))
    with pytest.raises(k8s.Refused, match=f"{tool} get: boom"):
        getattr(c, tool)("get")


def test_down_uninstalls_installed_releases_in_reverse_order(tmp_path):
    def answer(argv):
        if "get-contexts" in argv:
            return 0, "minikube\n", ""
        if "nodes" in argv:
            return 0, "node/minikube\n", ""
        return (1 if "status" in argv and "lh-etl" in argv else 0), "", ""

    c, calls = cluster(tmp_path, answer)
    c.down()
    removed = [a[a.index("uninstall") + 1] for a in calls if "uninstall" in a]
    assert removed == [f"lh-{p}" for p in reversed(k8s.SUPPORTED) if p != "etl"]


def test_reset_without_confirmation_deletes_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv("CONFIRM", raising=False)
    c, calls = cluster(tmp_path)
    with pytest.raises(k8s.Refused, match="CONFIRM=yes"):
        c.reset()
    assert not calls


@pytest.mark.parametrize("failing,raises", [((), False), (("build",), False), (("build", "update"), True)])
def test_deps_updates_when_the_locked_build_fails(tmp_path, failing, raises):
    c, calls = cluster(tmp_path, lambda argv: (1 if argv[2] in failing else 0, "", "stale lock"))
    with mock.patch("kube.cluster.repo_config", return_value=""):
        if raises:
            with pytest.raises(k8s.Refused, match="helm dependency cert-manager: stale lock"):
                c.deps()
        else:
            c.deps()
            assert len(calls) == len(k8s.SUPPORTED) * (1 + len(failing))
    assert any(a[2] == "update" for a in calls) == bool(failing)


@pytest.mark.parametrize("free_kb,problem", [(1_000_000, "GB free"), (500_000_000, None)])
def test_doctor_reports_missing_tools_and_a_full_disk(tmp_path, free_kb, problem):
    def answer(argv):
        if argv[0] == "which":
            return int(argv[1] == "helm"), "", ""
        return 0, f"Filesystem 1K-blocks Used Available\noverlay 1 1 {free_kb} 1% /\n", ""

    found = cluster(tmp_path, answer)[0].doctor()
    assert found[0] == "helm is not installed"
    assert (problem in found[1]) if problem else len(found) == 1


@pytest.mark.parametrize("capacity,expected", [("2048Ki", 2048 * 1024), ("4096", 4096)])
def test_the_node_memory_is_read_in_bytes(tmp_path, capacity, expected):
    node = json.dumps({"status": {"capacity": {"memory": capacity}}})
    assert cluster(tmp_path, lambda argv: (0, node, ""))[0].mem_total() == expected


@pytest.mark.parametrize(
    "argv,method",
    [(["deps"], "deps"), (["down"], "down"), (["reset"], "reset"), (["metadata-ingest"], "metadata_ingest")],
)
def test_each_subcommand_calls_its_method(argv, method):
    c = mock.Mock()
    assert k8s.main(argv, cluster=c) == 0
    assert [name for name, *_ in c.method_calls] == [method]


def test_up_gets_normalised_profiles_with_governance_for_etl():
    c = mock.Mock()
    assert k8s.main(["up", "--profiles", "bi etl"], cluster=c) == 0
    c.up.assert_called_once_with(["cert-manager", "core", "etl", "governance", "bi"])


@pytest.mark.parametrize("problems,rc", [([], 0), (["helm is not installed"], 1)])
def test_the_doctor_subcommand_fails_on_a_problem(capsys, problems, rc):
    assert k8s.main(["doctor"], cluster=mock.Mock(**{"doctor.return_value": problems})) == rc
    assert ("FAIL: helm" in capsys.readouterr().out) == bool(problems)


class Proc:
    def __init__(self, cmd, **_):
        self.cmd, self.terminated, self.waited = cmd, False, False

    def poll(self):
        return None

    def terminate(self):
        self.terminated = True

    def wait(self):
        self.waited = True


@pytest.fixture
def procs(monkeypatch):
    started = []
    monkeypatch.setattr(forward.subprocess, "Popen", lambda cmd, **kw: started.append(Proc(cmd, **kw)) or started[-1])
    return started


CA = "-----BEGIN CERTIFICATE-----\nabc\n-----END CERTIFICATE-----\n"


def with_ca(argv, pem=CA):
    """The answer of a cluster whose Secret trino-cert holds `pem` as ca.crt."""
    return 0, base64.b64encode(pem.encode()).decode() if "trino-cert" in argv else "", ""


def test_forwarding_binds_loopback_and_stops_every_process(tmp_path, monkeypatch, procs):
    c, _ = cluster(tmp_path, with_ca)
    monkeypatch.setattr(forward, "listening", lambda port: bool(procs))  # free before the start, open after it
    with forward.forwarding(c, ["core"]):
        assert procs and not any(p.terminated for p in procs)
    assert all(p.terminated and p.waited for p in procs)
    assert all(p.cmd[:3] == ["kubectl", "--context", "minikube"] and "127.0.0.1" in p.cmd for p in procs)


def test_a_forward_that_never_opens_is_refused_and_stopped(tmp_path, monkeypatch, procs):
    c, _ = cluster(tmp_path, with_ca)
    monkeypatch.setattr(forward, "listening", lambda port: False)
    with pytest.raises(k8s.Refused, match="did not open port"):
        with forward.forwarding(c, ["core"], timeout=0):
            pytest.fail("the block must not run")
    assert procs and all(p.terminated for p in procs)


def test_the_forward_command_stops_every_process_on_ctrl_c(tmp_path, monkeypatch, procs, capsys):
    c, _ = cluster(tmp_path, with_ca)
    monkeypatch.setattr(c, "guard", lambda: None)
    monkeypatch.setattr(forward.time, "sleep", mock.Mock(side_effect=KeyboardInterrupt))
    assert forward.forward(c, ["core"]) == 0
    assert procs and all(p.terminated for p in procs)
    assert "http://127.0.0.1:" in capsys.readouterr().out
    assert (tmp_path / "deploy/config/tls/ca.pem").read_text() == CA


@pytest.mark.parametrize("pem", ["", CA + "-----BEGIN PRIVATE KEY-----\n"])
def test_forwarding_without_a_ca_certificate_is_refused_and_writes_nothing(tmp_path, procs, pem):
    c, _ = cluster(tmp_path, lambda argv: with_ca(argv, pem))
    with pytest.raises(k8s.Refused, match="run make up"):
        forward.start(c, ["core"])
    assert not procs and not (tmp_path / "deploy/config/tls/ca.pem").exists()


def test_trinos_certificate_is_applied_waited_for_and_its_ca_replaces_the_hosts(tmp_path):
    c, calls = cluster(tmp_path, with_ca)
    out = tmp_path / "deploy/config/tls/ca.pem"
    out.parent.mkdir(parents=True)
    out.write_text("of an earlier cluster")
    assert c.ensure_trino_certificate() == out.read_text() == CA
    assert calls[0][-1].endswith("deploy/k8s/cert-manager/trino.yaml")
    assert calls[1][-1] == "certificate/trino"


def test_listening_tells_an_open_port_from_a_closed_one():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        port = s.getsockname()[1]
        assert forward.listening(port)
    assert not forward.listening(port)


def test_the_ca_is_applied_until_the_webhook_answers_and_then_waited_for(tmp_path):
    answers = iter([1, 1])
    c, calls = cluster(tmp_path, lambda argv: (next(answers, 0) if "apply" in argv else 0, "", "no endpoints"))
    with mock.patch("kube.cluster.time.sleep"):
        c.ensure_ca()
    verbs = [argv[3] if argv[3] != "-n" else argv[5] for argv in calls]
    assert verbs == ["apply", "apply", "apply", "wait", "wait"]
    assert calls[0][-1].endswith("deploy/k8s/cert-manager/ca.yaml")
    assert calls[-1][-1] == "clusterissuer/lakehouse-ca"


def test_a_webhook_that_never_answers_fails_up(tmp_path):
    c, calls = cluster(tmp_path, lambda argv: (1, "", "no endpoints"))
    with mock.patch("kube.cluster.time.sleep"), pytest.raises(k8s.Refused, match="no endpoints"):
        c.ensure_ca(attempts=2)
    assert len(calls) == 2


def test_the_ca_has_the_settings_of_adr_0015():
    docs = list(yaml.safe_load_all((ROOT / "deploy/k8s/cert-manager/ca.yaml").read_text()))
    assert [(d["kind"], d["metadata"]["name"]) for d in docs] == [
        ("Issuer", "selfsigned"),
        ("Certificate", "lakehouse-ca"),
        ("ClusterIssuer", "lakehouse-ca"),
    ]
    spec = docs[1]["spec"]
    assert spec["isCA"] is True and spec["duration"] == "87600h"
    assert spec["privateKey"] == {"algorithm": "ECDSA", "size": 256, "rotationPolicy": "Never"}
    trino = ["trino", "trino.lakehouse-core.svc", "trino.lakehouse-core.svc.cluster.local"]
    permitted = {"dnsDomains": ["localhost", *trino], "ipRanges": ["127.0.0.1/32"]}
    assert spec["nameConstraints"] == {"critical": True, "permitted": permitted}
    assert docs[2]["spec"]["ca"]["secretName"] == spec["secretName"]
    assert docs[0]["metadata"]["namespace"] == docs[1]["metadata"]["namespace"] == common.ns("cert-manager")
    values = yaml.safe_load((ROOT / "deploy/k8s/cert-manager/values.yaml").read_text())["cert-manager"]
    assert values["global"]["leaderElection"]["namespace"] == common.ns("cert-manager")
    assert f"--namespace={common.ns('cert-manager')}" in values["cainjector"]["extraArgs"]


def test_trinos_certificate_has_the_settings_of_adr_0015():
    docs = yaml.safe_load_all((ROOT / "deploy/k8s/cert-manager/ca.yaml").read_text())
    ca = next(d for d in docs if d["kind"] == "Certificate")
    permitted = ca["spec"]["nameConstraints"]["permitted"]
    cert = yaml.safe_load((ROOT / "deploy/k8s/cert-manager/trino.yaml").read_text())
    assert cert["metadata"] == {"name": "trino", "namespace": common.ns("core")}
    spec = cert["spec"]
    assert spec["secretName"] == "trino-cert" and spec["issuerRef"]["name"] == "lakehouse-ca"
    assert (spec["duration"], spec["renewBefore"]) == ("2160h", "720h")
    assert spec["privateKey"] == {"algorithm": "ECDSA", "size": 256, "encoding": "PKCS8"}
    assert spec["usages"] == ["digital signature", "server auth"]
    assert spec["additionalOutputFormats"] == [{"type": "CombinedPEM"}]
    assert spec["dnsNames"] == permitted["dnsDomains"] and spec["ipAddresses"] == ["127.0.0.1"]
    config = (ROOT / "deploy/config/trino/config.properties").read_text()
    for key in ("http-server.https.keystore", "internal-communication.https.keystore"):
        assert f"{key}.path=/etc/trino/tls/tls-combined.pem\n" in config
    assert "internal-communication.https.truststore.path=/etc/trino/tls/ca.crt\n" in config
