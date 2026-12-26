import base64
import itertools
import json
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tomllib
from pathlib import Path
from unittest import mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import k8s  # noqa: E402
from kube import encryption, forward, kubelet  # noqa: E402
from kube.cluster import CODE_CONFIGMAPS, SETUP_JOBS  # noqa: E402
from kube.config import labconfig  # noqa: E402
from kube.smoke.security import may_read_secrets, secret_readers  # noqa: E402

BUDGETS = tomllib.loads((ROOT / "deploy" / "budgets.toml").read_text())
GIB = 2**30


@pytest.fixture(autouse=True)
def minikube_home(tmp_path, monkeypatch):
    """No test may touch the real ~/.minikube: the encryption key lives there."""
    monkeypatch.setenv("MINIKUBE_HOME", str(tmp_path / "home"))
    return tmp_path / "home" / ".minikube"


def test_only_the_minikube_context_is_accepted():
    k8s.require_minikube(["minikube", "prod"], ["minikube"])
    for contexts, nodes in (
        (["prod"], []),
        (["docker-desktop"], ["docker-desktop"]),
        (["minikube", "prod"], ["gke-node-1"]),
        (["minikube"], []),
    ):
        with pytest.raises(k8s.Refused):
            k8s.require_minikube(contexts, nodes)
    with pytest.raises(k8s.Refused, match="expected exactly"):
        k8s.require_minikube(["minikube"], ["minikube", "other"])


def test_every_cluster_call_is_pinned_to_the_minikube_context():
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        return 0, "{}", ""

    c = k8s.Cluster(runner=fake)
    c.kubectl("get", "pods")
    c.helm("list")
    c.minikube("status")
    assert calls[0][:3] == ["kubectl", "--context", "minikube"]
    assert calls[1][:3] == ["helm", "--kube-context", "minikube"]
    assert calls[2][:3] == ["minikube", "-p", "minikube"]


def test_guard_refuses_a_foreign_cluster_before_any_change():
    seen = []

    def fake(argv, stdin, timeout):
        seen.append(list(argv))
        if argv[-2:] == ["-o", "name"]:
            return 0, "prod\nminikube\n", ""
        return 0, "node/gke-1\n", ""

    with pytest.raises(k8s.Refused):
        k8s.Cluster(runner=fake).guard()
    assert not [a for a in seen if "apply" in a or "install" in a]


def test_main_down_refuses_foreign_context(capsys):
    def fake(argv, stdin, timeout):
        return (0, "prod\n", "") if argv[-2:] == ["-o", "name"] else (1, "", "")

    assert k8s.main(["down"], cluster=k8s.Cluster(runner=fake)) == 1
    assert "minikube" in capsys.readouterr().err


@pytest.mark.parametrize("raw", ["etl", "etl,core", " core , etl ", ""])
def test_profiles_normalise_with_the_ca_before_core(raw):
    assert k8s.normalize_profiles(raw)[:2] == ["cert-manager", "core"]


@pytest.mark.parametrize("raw", ["", "core", "etl", "bi,ai,obs", "core obs etl", "governance,etl"])
def test_every_profile_set_has_core_and_governance_once(raw):
    names = k8s.normalize_profiles(raw)
    assert names.count("core") == 1 and names.count("governance") == 1


def test_every_allowed_profile_set_fits_the_budget():
    others = [p for p in k8s.SUPPORTED if p != "core"]
    for n in range(len(others) + 1):
        for chosen in itertools.combinations(others, n):
            profiles = k8s.normalize_profiles(",".join(chosen))
            k8s.budget_guard(profiles, BUDGETS, int(BUDGETS["k8s"]["mem_total_gib"] * GIB))


@pytest.mark.parametrize("raw", ["data", "etl;id", "ETL", "../x"])
def test_unsupported_or_unsafe_profiles_are_refused(raw):
    with pytest.raises(k8s.Refused):
        k8s.normalize_profiles(raw)


@pytest.mark.parametrize("profile", ["core", "etl"])
def test_quota_and_limitrange_render_from_budgets(profile):
    q = k8s.render_quota(profile, BUDGETS)["spec"]["hard"]
    assert q["limits.memory"] == f"{int(BUDGETS['profiles'][profile] * 1024)}Mi"
    assert q["requests.memory"] == f"{int(BUDGETS['k8s']['requests'][profile] * 1024)}Mi"
    lr = k8s.render_limitrange(profile, BUDGETS)["spec"]["limits"][0]
    assert (
        lr["defaultRequest"]["memory"] == f"{BUDGETS['k8s']['request_min_mib']}Mi"
        and lr["default"]["memory"] == "256Mi"
    )
    assert k8s.render_namespace(profile)["metadata"]["name"] == f"lakehouse-{profile}"


def test_budget_guard_follows_the_formula():
    k8s.budget_guard(["core", "etl"], BUDGETS, int(21.4 * GIB))  # 5.0 + 3.75 + 1.0 = 9.75 <= 19.4
    with pytest.raises(k8s.Refused, match="exceed"):
        k8s.budget_guard(["core", "etl"], BUDGETS, 10 * GIB)


def test_secrets_split_from_plain_values():
    plain, secret = k8s.split_env(
        {
            "S3_SECRET_KEY": "x",
            "JUPYTER_TOKEN": "t",
            "S3_ACCESS_KEY": "a",
            "POLARIS_DB_PASSWORD": "p",
            "PORT_TRINO": "8090",
            "CPORT_FLIPT": "8080",
            "CPORT_TRINO": "8080",
            "CPORT_TRINO_HTTPS": "8443",
            "CPORT_DAGSTER_GRPC": "4000",
            "CPORT_SPARK_UI": "4040",
            "CPORT_SPARK_CONNECT": "15002",
            "POLARIS_CATALOG": "lakehouse",
            "POLARIS_ROOT_CLIENT_ID": "id",
            "OPENMETADATA_ADMIN_PASSWORD": "old",
        },
        labconfig.secret_names(),
    )
    assert plain["POLARIS_ROOT_CLIENT_ID"] == "id" and secret.pop("OPENMETADATA_ADMIN_PASSWORD") == "old"
    assert {"S3_SECRET_KEY", "JUPYTER_TOKEN", "S3_ACCESS_KEY", "POLARIS_DB_PASSWORD"} == set(secret)
    assert plain["POLARIS_CATALOG"] == "lakehouse" and plain["PORT_TRINO"] == "8090"
    assert not any("SECRET" in k or "PASSWORD" in k for k in plain)


def test_secret_objects_are_base64_and_never_logged_as_plain():
    s = k8s.render_secret("x", "ns", {"a": "hunter2"})
    assert s["data"]["a"] != "hunter2" and "hunter2" not in json.dumps(s)


def test_alias_map_covers_other_profiles_only():
    m = k8s.alias_map(["core", "etl"])
    assert m["etl"] == {
        "polaris": "core",
        "postgres": "core",
        "seaweedfs": "core",
        "seaweedfs-s3": "core",
        "trino": "core",
        "portal": "core",
        "polaris-console": "core",
        "flipt": "core",
        "oauth2-proxy-flipt": "core",
    }
    assert set(m["core"]) == {"dagster-daemon", "dagster-webserver", "jupyterlab", "redpanda", "shop-api", "spark"}
    a = k8s.render_alias("trino", "core", "etl")
    assert a["spec"] == {"type": "ExternalName", "externalName": "trino.lakehouse-core.svc.cluster.local"}


def test_static_service_map_matches_the_charts_workloads():
    """The map lists the long-running workloads of the charts (the drift test's MAP, minus Jobs)."""
    from tests.unit.test_k8s_drift import MAP

    running = {name: chart for name, (chart, kind, *_) in MAP.items() if kind != "Job"}
    assert {n: p for n, p in k8s.SERVICES.items() if n not in k8s.JOBS} == running


def test_every_env_url_host_resolves_in_every_namespace():
    env = (ROOT / "deploy" / "settings.toml").read_text()
    for host in ("postgres", "polaris", "seaweedfs-s3", "trino"):
        if host + ":" in env:
            assert host in k8s.alias_map(list(k8s.SUPPORTED))["etl"]


def test_repo_config_lists_https_repositories_only(tmp_path):
    f = tmp_path / "Chart.yaml"
    f.write_text("dependencies:\n  - repository: https://example.org/charts\n  - repository: file://../lib\n")
    out = yaml.safe_load(k8s.repo_config([f]))
    assert [r["url"] for r in out["repositories"]] == ["https://example.org/charts"]


@pytest.mark.parametrize("raw", ["governance", "bi", "ai", "obs", "etl,governance,bi,ai,obs"])
def test_all_six_profiles_are_supported(raw):
    assert k8s.normalize_profiles(raw)[:2] == ["cert-manager", "core"]
    assert set(k8s.normalize_profiles(raw)) <= set(k8s.SUPPORTED)


def test_tree_files_flatten_paths_without_slashes(tmp_path):
    (tmp_path / "a" / "b").mkdir(parents=True)
    (tmp_path / "a" / "b" / "__init__.py").write_text("x")
    (tmp_path / "a" / "c.py").write_text("y")
    out = k8s.tree_files(tmp_path, ["a/**/*.py"], "p/")
    assert out == {"p--a--b--__init__.py": "x", "p--a--c.py": "y"}
    (tmp_path / "bad--name.py").write_text("z")
    with pytest.raises(k8s.Refused):
        k8s.tree_files(tmp_path, ["*.py"])


def test_db_bootstrap_extracts_one_key_per_psql_call():
    out = k8s.db_bootstrap("psql --dbname keycloak_db'  <<'SQL'\nSELECT 1;\nSQL\n")
    assert list(out) == ["1-keycloak_db.sql"] and out["1-keycloak_db.sql"].startswith("SELECT 1;")
    with pytest.raises(k8s.Refused):
        k8s.db_bootstrap("echo nothing")
    for script in k8s.DB_SCRIPTS.values():
        assert k8s.db_bootstrap((ROOT / "scripts" / script).read_text())


def test_fill_replaces_known_placeholders_only():
    assert k8s.fill("a ${X} ${Y}", {"X": "1"}) == "a 1 ${Y}"


def test_forward_plan_uses_ports_toml_host_and_container_ports():
    ports = tomllib.loads((ROOT / "deploy/ports.toml").read_text())
    plan = k8s.forward_plan(ports, ["core", "etl"])
    assert (
        "lakehouse-etl",
        "dagster-webserver",
        ports["profiles"]["etl"]["dagster"],
        ports["container"]["dagster"],
    ) in plan
    assert all(h != 0 for _, _, h, _ in plan)
    assert not [p for p in k8s.forward_plan(ports, ["core"]) if p[0] == "lakehouse-etl"]


def driver_source() -> str:
    """The entry point and every module of scripts/kube/."""
    scripts = ROOT / "scripts"
    return "\n".join(f.read_text() for f in [scripts / "k8s.py", *sorted((scripts / "kube").rglob("*.py"))])


def test_cli_modules_use_no_shell():
    src = driver_source()
    assert "def run(" in src and "class ObsSmoke" in src  # the scan reaches the modules and subpackage
    assert "shell=True" not in src and "os.system" not in src


# ---- Makefile and settings ----


def make(*args):
    return subprocess.run(["make", "-f", str(ROOT / "Makefile"), *args], cwd=ROOT, capture_output=True, text=True)


@pytest.mark.parametrize("target", ["up", "forward", "smoke"])
@pytest.mark.parametrize("profiles", ["etl; echo INJECTED", "$$(echo INJECTED)", "`id`", "etl|id", "a>b"])
def test_k8s_targets_reject_unsafe_profiles(target, profiles):
    r = make(target, f"PROFILES={profiles}")
    assert r.returncode == 2 and "invalid PROFILES" in r.stdout
    assert "INJECTED" not in r.stdout.replace("echo INJECTED", "")


def test_k8s_targets_are_documented_and_phony():
    text = (ROOT / "Makefile").read_text()
    phony = next(line for line in text.splitlines() if line.startswith(".PHONY")).split()
    helptext = make("help").stdout
    for t in ("deps", "doctor", "up", "forward", "smoke", "down", "reset"):
        assert t in phony and f"  {t} " in helptext
    for t in phony:
        assert not t.startswith(("k8s-", "smoke-"))


def test_settings_allow_only_make_targets_never_raw_kubectl_or_helm():
    allow = json.loads((ROOT / ".claude/settings.json").read_text())["permissions"]["allow"]
    assert not [a for a in allow if any(t in a for t in ("kubectl", "helm", "minikube", "k8s", "smoke-"))]
    assert {f"Bash(make {t})" for t in ("deps", "up", "forward", "smoke", "down")} <= set(allow)
    assert "Bash(make reset)" not in allow, "reset destroys the cluster and stays a prompt"
    assert "Bash(make doctor)" not in allow


@pytest.mark.parametrize(("docker", "expected"), [((0, "4\n"), 4), ((0, "64\n"), 8), ((1, ""), 8), ((0, "0\n"), 8)])
def test_minikube_cpus_are_capped_at_dockers_cpu_count(docker, expected):
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if argv[:2] == ["docker", "info"]:
            return (*docker, "")
        return (1, "", "") if "status" in argv else (0, "", "")

    k8s.Cluster(runner=fake).start_minikube()
    assert f"--cpus={expected}" in calls[-1]


def test_down_waits_until_the_pods_are_gone():
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if "get-contexts" in argv:
            return 0, "minikube\n", ""
        return 0, "node/minikube\n" if "nodes" in argv else "", ""

    k8s.Cluster(runner=fake).down(["core"])
    uninstall = next(a for a in calls if "uninstall" in a)
    assert uninstall[-5:] == ["-n", "lakehouse-core", "--cascade", "foreground", "--wait"]


def test_apply_with_no_objects_calls_nothing():
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        return 0, "", ""

    k8s.Cluster(runner=fake).apply()
    assert not calls


def test_up_enables_metrics_server_for_kubectl_top():
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        return 0, "", ""

    k8s.Cluster(runner=fake).enable_metrics()
    assert calls == [["minikube", "-p", "minikube", "addons", "enable", "metrics-server"]]


def test_the_driver_neither_runs_compose_nor_reads_the_compose_directory():
    assert not re.search(r'deploy/compose|"compose"|docker compose', driver_source())


def up_calls(tmp_path, monkeypatch, releases: str) -> list:
    """`up core` with a rebuilt superset image; `releases` is what `helm list -q` prints."""
    calls = []

    def pod(name, image, owner="ReplicaSet"):
        meta = {"name": name, "ownerReferences": [{"kind": owner}]}
        return {"metadata": meta, "spec": {"containers": [{"image": image}]}}

    pods = [
        pod("superset-1", "lakehouse/superset:6.1.0"),
        pod("opensearch-0", "opensearchproject/opensearch:3.4.0", "StatefulSet"),
        pod("superset-init-1", "lakehouse/superset:6.1.0", "Job"),
    ]

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if argv[0] == "helm" and "list" in argv:
            return 0, releases, ""
        if "pods" in argv:
            return 0, json.dumps({"items": pods}), ""
        if "deployment,statefulset" in argv:
            return 0, "deployment.apps/superset\n", ""
        return 0, "Running" if "status" in argv else "", ""

    env = tmp_path / ".env"
    env.write_text("POLARIS_CATALOG=lakehouse\n")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))
    c = k8s.Cluster(runner=fake)
    for name in ("guard", "apply", "pin_recreate", "create_flags"):
        monkeypatch.setattr(c, name, lambda *a: None)
    monkeypatch.setattr(c, "mem_total", lambda: 64 * GIB)
    monkeypatch.setattr(c, "sync_images", lambda *a: {"lakehouse/superset:6.1.0": "sha256:b"})
    monkeypatch.setattr(c, "config_objects", lambda profiles: [])
    monkeypatch.setattr(c, "trino_config", lambda src, values: src)
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    c.up(["core"])
    return calls


def test_up_packages_the_current_chart_library_before_the_release(tmp_path, monkeypatch):
    calls = up_calls(tmp_path, monkeypatch, "")
    chart = k8s.ROOT / "deploy/k8s/core"
    package = next(i for i, a in enumerate(calls) if "package" in a)
    assert calls[package][-3:] == [str(chart.parent / "lib"), "--destination", str(chart / "charts")]
    assert package < next(i for i, a in enumerate(calls) if "upgrade" in a)


@pytest.mark.skipif(not shutil.which("helm"), reason="needs helm")
def test_refresh_lib_replaces_an_older_packaged_copy(tmp_path):
    lib = tmp_path / "deploy/k8s/lib"
    shutil.copytree(k8s.ROOT / "deploy/k8s/lib", lib)
    chart = tmp_path / "deploy/k8s/core"
    c = k8s.Cluster()
    c.root = tmp_path
    c.refresh_lib(chart)
    (lib / "templates/_new.tpl").write_text('{{- define "lib.new" -}}{{- end -}}')
    c.refresh_lib(chart)
    archives = list((chart / "charts").glob("*.tgz"))
    assert len(archives) == 1
    with tarfile.open(archives[0]) as tar:
        assert "lib/templates/_new.tpl" in tar.getnames()


def test_up_replaces_only_the_pods_of_a_rebuilt_image_without_a_surge(tmp_path, monkeypatch):
    calls = up_calls(tmp_path, monkeypatch, "lh-core\n")
    assert not [a for a in calls if "restart" in a], "rollout restart surges past the namespace quota"
    deletes = [a[a.index("delete") :] for a in calls if "delete" in a and "pod" in a]
    assert deletes == [["delete", "pod", "superset-1", "--wait=true"]]
    status = [a[a.index("rollout") :] for a in calls if "rollout" in a]
    assert status == [["rollout", "status", "deployment.apps/superset", "--timeout=10m"]]


def test_up_removes_the_shared_secrets_except_where_an_old_release_still_runs(tmp_path, monkeypatch):
    def removed(calls):
        return {a[a.index("-n") + 1]: a[a.index("secret") + 1 : -1] for a in calls if "delete" in a and "secret" in a}

    old = ["lakehouse-secrets", "trino-tls"]  # the latter: Trino's key pair from before cert-manager
    assert removed(up_calls(tmp_path, monkeypatch, "lh-x\n")) == {"lakehouse-core": old}
    gone = removed(up_calls(tmp_path, monkeypatch, ""))
    assert set(gone) == {k8s.ns(p) for p in k8s.SUPPORTED}
    assert gone["lakehouse-ai"] == gone["lakehouse-core"] == old


def test_up_replaces_no_pod_of_a_new_release(tmp_path, monkeypatch):
    calls = up_calls(tmp_path, monkeypatch, "")
    assert not [a for a in calls if ("delete" in a and "secret" not in a) or "rollout" in a]


def test_up_runs_the_setup_jobs_again_on_an_installed_core_release(tmp_path, monkeypatch):
    """A Job is deleted before the upgrade that would change it, so that helm creates it anew; catalog-init is created
    only by the upgrade that follows the pod replacement."""
    jobs = ["job/polaris-bootstrap", "job/polaris-catalog-init"]
    off = "workloads.polaris-catalog-init.enabled=false"

    def steps(calls):
        out = []
        for a in calls:
            if "upgrade" in a:
                out.append("upgrade without catalog-init" if off in a else "upgrade")
            elif "delete" in a and "pod" in a:
                out.append("replace pods")
            elif set(jobs) & set(a):
                verb = "delete" if "delete" in a else "wait"
                out.append(f"{verb} {' '.join(j.removeprefix('job/polaris-') for j in a if j in jobs)}")
        return out

    assert steps(up_calls(tmp_path, monkeypatch, "lh-core\n")) == [
        "delete bootstrap catalog-init",
        "upgrade without catalog-init",
        "replace pods",
        "upgrade",
        "wait catalog-init",
        "wait bootstrap catalog-init",
    ]
    assert steps(up_calls(tmp_path, monkeypatch, "")) == ["upgrade", "wait bootstrap catalog-init"]


def test_every_job_that_is_no_helm_hook_is_run_again_by_up():
    """A new setup Job must be a hook or be listed, or a finished one stays as it is on an installed release."""
    unhooked = {}
    for profile in k8s.SUPPORTED:
        values = yaml.safe_load((k8s.ROOT / "deploy/k8s" / profile / "values.yaml").read_text())
        for name, w in values.get("workloads", {}).items():
            hooked = "helm.sh/hook" in w.get("annotations", {})
            if w.get("kind") == "Job" and w.get("enabled", True) and not hooked:
                unhooked.setdefault(profile, []).append(name)
    assert {p: sorted(n) for p, n in unhooked.items()} == {p: sorted(n) for p, n in SETUP_JOBS.items()}


CORE_IMAGE = "lakehouse/postgres:17.12-pgvector0.8.7"


def up_with_env(
    tmp_path,
    monkeypatch,
    mode: str,
    releases: str = "lh-core\n",
    image: str = "sha256:a",
    fail: str = "",
    code: str = "v1",
) -> list:
    """`up core` with SOME_KEY=`mode` and a postgres image built as `image`; returns the pods it deleted. The cluster,
    here a file, keeps what it is given from one call to the next; `fail` names a command that fails."""
    deleted = []
    cluster = tmp_path / "cluster.json"

    def pod(name, **container):
        meta = {"name": name, "ownerReferences": [{"kind": "ReplicaSet"}]}
        return {"metadata": meta, "spec": {"containers": [{"image": "x", **container}]}}

    pods = [
        pod("from-1", envFrom=[{"configMapRef": {"name": "lakehouse-env"}}]),
        pod("key-1", env=[{"name": "A", "valueFrom": {"configMapKeyRef": {"name": "lakehouse-env", "key": "A"}}}]),
        pod("secret-1", envFrom=[{"secretRef": {"name": "lakehouse-secrets"}}]),
        pod("plain-1"),
    ]
    mounted = pod("volume-1")
    mounted["spec"]["volumes"] = [{"name": "s", "secret": {"secretName": "lakehouse-secrets"}}]
    pods.append(mounted)
    pods.append(pod("image-1", image=CORE_IMAGE))
    writer = pod("writer-1")
    writer["spec"]["volumes"] = [{"name": "code", "configMap": {"name": "audit-writer-code"}}]
    pods.append(writer)
    other = pod("other-1")  # a mounted ConfigMap that holds no code of CODE_CONFIGMAPS
    other["spec"]["volumes"] = [{"name": "sql", "configMap": {"name": "db-bootstrap"}}]
    pods.append(other)

    def fake(argv, stdin, timeout):
        if fail and fail in argv:
            return 1, "", "boom"
        if "lakehouse-rollout" in argv:
            return 0, cluster.read_text() if cluster.exists() else "", ""
        if "apply" in argv:
            for o in json.loads(stdin)["items"]:
                if o["metadata"]["name"] == "lakehouse-rollout":
                    cluster.write_text(o["data"]["record"])
        if argv[1:3] == ["image", "inspect"]:
            return 0, image + "\n", ""
        if argv[-2:] == ["image", "ls"]:
            return 0, f"docker.io/{CORE_IMAGE}\n", ""
        if argv[0] == "helm" and "list" in argv:
            return 0, releases, ""
        if "pods" in argv:
            return 0, json.dumps({"items": pods}), ""
        if "delete" in argv and "pod" in argv:
            deleted.extend(argv[argv.index("pod") + 1 : -1])
        return 0, "Running" if "status" in argv else "", ""

    env = tmp_path / ".env"
    env.write_text("POLARIS_CATALOG=lakehouse\n")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))
    c = k8s.Cluster(runner=fake)
    for name in ("guard", "pin_recreate", "create_flags"):
        monkeypatch.setattr(c, name, lambda *a: None)
    monkeypatch.setattr(c, "mem_total", lambda: 64 * GIB)
    n = "lakehouse-core"
    objs = [
        {"kind": "ConfigMap", "metadata": {"name": "lakehouse-env", "namespace": n}, "data": {"SOME_KEY": mode}},
        {"kind": "Secret", "metadata": {"name": "lakehouse-secrets", "namespace": n}, "data": {"P": "eA=="}},
        {"kind": "ConfigMap", "metadata": {"name": "audit-writer-code", "namespace": n}, "data": {"a.py": code}},
        {"kind": "ConfigMap", "metadata": {"name": "db-bootstrap", "namespace": n}, "data": {"a.sql": code}},
    ]
    monkeypatch.setattr(c, "config_objects", lambda profiles: objs)
    monkeypatch.setattr(c, "trino_config", lambda src, values: src)
    monkeypatch.setattr(Path, "is_dir", lambda self: True)
    c.up(["core"])
    return deleted


def test_up_replaces_the_pods_that_read_changed_env(tmp_path, monkeypatch):
    up_with_env(tmp_path, monkeypatch, "none", releases="")
    assert up_with_env(tmp_path, monkeypatch, "none") == []
    assert up_with_env(tmp_path, monkeypatch, "oauth2") == ["from-1", "key-1"]
    assert up_with_env(tmp_path, monkeypatch, "oauth2") == []


def test_up_gives_the_clients_the_clusters_ca_before_their_releases_and_replaces_them_when_it_changes(
    tmp_path, monkeypatch
):
    events, ca = [], ["-----BEGIN CERTIFICATE-----\nold\n"]
    volume = {"name": "trino-ca", "secret": {"secretName": "trino-ca"}}
    owner = {"ownerReferences": [{"kind": "ReplicaSet"}]}
    client = {"metadata": {"name": "client-1"} | owner, "spec": {"volumes": [volume], "containers": [{"image": "x"}]}}

    def fake(argv, stdin, timeout):
        if argv[0] == "helm" and "list" in argv:
            return 0, "lh-x\n", ""
        if argv[0] == "helm" and "upgrade" in argv:
            events.append(("release", argv[argv.index("upgrade") + 2]))
        if "trino-cert" in argv:
            return 0, base64.b64encode(ca[0].encode()).decode(), ""
        if "pods" in argv:
            return 0, json.dumps({"items": [client]}), ""
        if "delete" in argv and "pod" in argv:
            events.append(("delete", argv[argv.index("pod") + 1]))
        return 0, "Running" if "status" in argv else "", ""

    env = tmp_path / ".env"
    env.write_text("POLARIS_CATALOG=lakehouse\n")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))
    c = k8s.Cluster(runner=fake)
    c.root = tmp_path  # up writes the host's CA there
    copy_config(tmp_path)
    for name in ("guard", "pin_recreate", "ensure_env_file", "ensure_ca", "refresh_lib", "check_chart_dependencies"):
        monkeypatch.setattr(c, name, lambda *a: None)
    for name in ("start_minikube", "enable_metrics", "ensure_om_jwt_keys", "ensure_polaris_token_keys"):
        monkeypatch.setattr(c, name, lambda *a: None)
    monkeypatch.setattr(c, "secrets_encrypted", lambda: True)
    monkeypatch.setattr(c, "mem_total", lambda: 64 * GIB)
    monkeypatch.setattr(c, "sync_images", lambda *a: {})
    monkeypatch.setattr(c, "config_objects", lambda profiles: [])

    def apply(*objs):
        events.extend(("ca", o["metadata"]["namespace"]) for o in objs if o["metadata"].get("name") == "trino-ca")

    monkeypatch.setattr(c, "apply", apply)
    record = {"env": {}, "images": {}}
    monkeypatch.setattr(c, "read_rollout", lambda: json.loads(json.dumps(record)))
    monkeypatch.setattr(c, "save_rollout", lambda r: record.update(json.loads(json.dumps(r))))

    def up():
        events.clear()
        c.up(["cert-manager", "etl"])
        return events

    first = up()
    assert first.index(("ca", "lakehouse-etl")) < first.index(("release", "lh-etl"))
    assert ("delete", "client-1") in first
    assert ("delete", "client-1") not in up()
    ca[0] = "-----BEGIN CERTIFICATE-----\nnew\n"
    assert ("delete", "client-1") in up()


def test_up_replaces_the_audit_writer_only_after_a_change_to_its_code(tmp_path, monkeypatch):
    up_with_env(tmp_path, monkeypatch, "none", releases="")
    assert up_with_env(tmp_path, monkeypatch, "none") == []
    assert up_with_env(tmp_path, monkeypatch, "none", code="v2") == ["writer-1"]
    assert up_with_env(tmp_path, monkeypatch, "none", code="v2") == []


def test_every_code_configmap_is_mounted_by_a_chart():
    """A renamed volume or ConfigMap would silently stop the pod from being replaced."""
    mounted = set()
    for profile in k8s.SUPPORTED:
        values = yaml.safe_load((k8s.ROOT / "deploy/k8s" / profile / "values.yaml").read_text())
        for w in values.get("workloads", {}).values():
            mounted |= {v["configMap"]["name"] for v in w.get("volumes", []) if "configMap" in v}
    assert set(CODE_CONFIGMAPS) <= mounted


def test_up_replaces_env_readers_and_built_images_of_a_release_with_no_record(tmp_path, monkeypatch):
    assert up_with_env(tmp_path, monkeypatch, "none") == [
        "from-1",
        "key-1",
        "secret-1",
        "volume-1",
        "image-1",
        "writer-1",
    ]


def test_the_rollout_record_is_a_secret_and_reads_back():
    """It holds hashes of Secret values, so it must be nothing a ConfigMap reader sees."""
    applied = []

    def fake(argv, stdin, timeout):
        if "apply" in argv:
            applied.extend(json.loads(stdin)["items"])
        return 0, applied[-1]["data"]["record"] if "get" in argv else "", ""

    record = {"env": {"lakehouse-core": {"Secret/x": "abc"}}, "images": {}, "loaded": {}}
    c = k8s.Cluster(runner=fake)
    c.save_rollout(record)
    assert [o["kind"] for o in applied] == ["Secret"]
    assert c.read_rollout() == record


def test_up_replaces_the_pods_that_another_checkout_deployed_over(tmp_path, monkeypatch):
    """The record is in the cluster, so a checkout sees that another one deployed other env and images since (#370)."""

    def up(mode, image):  # each call is a Cluster of its own, with only the cluster's record in common
        return up_with_env(tmp_path, monkeypatch, mode, image=image)

    up("none", "sha256:a")
    assert up("oauth2", "sha256:b") == ["from-1", "key-1", "image-1"]
    assert up("none", "sha256:a") == ["from-1", "key-1", "image-1"]
    assert up("none", "sha256:a") == []


def test_up_replaces_the_pods_after_a_failed_up_of_other_env(tmp_path, monkeypatch):
    """The failed one applied its ConfigMap, and a pod may have restarted since: the old values are no proof."""
    up_with_env(tmp_path, monkeypatch, "none")
    with pytest.raises(k8s.Refused):
        up_with_env(tmp_path, monkeypatch, "oauth2", fail="upgrade")
    assert up_with_env(tmp_path, monkeypatch, "none") == ["from-1", "key-1"]


@pytest.mark.parametrize(
    "row",
    [
        "secrets    []    []    [get list]",
        "secrets    []    [lakehouse-secrets]    [get]",
        "secrets.*    []    []    [watch]",
        "*.*    []    []    [*]",
        "secrets    []    [lakehouse-ca]    [patch]",
        "secrets    []    []    [update]",
        "secrets    []    []    [deletecollection]",
    ],
)
def test_a_rule_that_reads_secrets_is_found(row):
    assert secret_readers("Resources   Non-Resource URLs   Resource Names   Verbs\n" + row) == [row]


def test_rules_that_do_not_read_secrets_are_ignored():
    rows = (
        "selfsubjectreviews.authentication.k8s.io    []    []    [create]\n"
        "configmaps    []    []    [get list]\n"
        "secrets    []    []    [create]\n"
        "    [/api/*]    []    [get]"
    )
    assert secret_readers(rows) == []


def smoke(tmp_path, monkeypatch, answers):
    """A Smoke whose kubectl answers by substring of the command."""
    env = tmp_path / ".env"
    env.write_text("")
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))

    def fake(argv, stdin, timeout):
        line = " ".join(argv)
        return 0, next(out for key, out in answers.items() if key in line), ""

    return k8s.Smoke(k8s.Cluster(runner=fake), ["core"])


OWN_ROW = "secrets    []    [lh-cert-manager-webhook-ca]    [get list watch update]"


@pytest.mark.parametrize(
    "account,namespace,row,allowed",
    [
        ("lh-cert-manager", "kube-system", "secrets    []    []    [get]", True),
        ("lh-cert-manager-cainjector", "lakehouse-core", "secrets    []    []    [get]", True),
        ("lh-cert-manager-webhook", "lakehouse-cert-manager", OWN_ROW, True),
        ("lh-cert-manager-webhook", "lakehouse-core", OWN_ROW, False),
        ("lh-cert-manager-webhook", "lakehouse-cert-manager", "secrets    []    []    [get]", False),
        ("lh-cert-manager-webhook", "lakehouse-cert-manager", "secrets    []    [lakehouse-ca]    [get]", False),
        (
            "lh-cert-manager-webhook",
            "lakehouse-cert-manager",
            "secrets    []    [lh-cert-manager-webhook-ca lakehouse-ca]    [get]",
            False,
        ),
        ("lh-cert-manager-webhook", "lakehouse-cert-manager", "*.*    []    []    [*]", False),
        ("default", "lakehouse-cert-manager", OWN_ROW, False),
    ],
)
def test_only_cert_manager_may_read_secrets(account, namespace, row, allowed):
    assert may_read_secrets(("lakehouse-cert-manager", account), namespace, row) is allowed
    assert not may_read_secrets(("lakehouse-core", account), namespace, row)


def test_smoke_checks_that_the_cluster_issuer_is_ready(tmp_path, monkeypatch, capsys):
    answers = {
        "wait --for=condition=Ready clusterissuer/lakehouse-ca": "",
        "wait --for=condition=Ready certificate/trino": "",
    }
    smoke(tmp_path, monkeypatch, answers).ca()
    out = capsys.readouterr().out
    assert "ok: ClusterIssuer lakehouse-ca is Ready" in out and "ok: Certificate trino is Ready" in out


def objects(*items):
    return json.dumps({"items": list(items)})


def test_smoke_fails_when_a_service_account_can_read_secrets(tmp_path, monkeypatch):
    sa = {"metadata": {"namespace": "lakehouse-core", "name": "default"}}
    answers = {
        "get ns": objects({"metadata": {"name": "kube-system"}}),
        "get serviceaccounts": objects(sa),
        "can-i": "selfsubjectreviews  []  []  [create]\nsecrets  []  []  [get]\n",
    }
    with pytest.raises(k8s.Refused, match="can read secrets in kube-system"):
        smoke(tmp_path, monkeypatch, answers).no_secret_access()


def test_smoke_fails_on_a_service_published_outside_the_cluster(tmp_path, monkeypatch):
    svc = {"metadata": {"namespace": "lakehouse-ai", "name": "chat"}, "spec": {"type": "NodePort"}}
    answers = {"get services": objects(svc), "get pods": objects()}
    with pytest.raises(k8s.Refused, match="service chat"):
        smoke(tmp_path, monkeypatch, answers).not_published()


def test_keep_up_restarts_a_forward_that_ends_and_gives_up_on_one_that_keeps_failing(capsys):
    def proc(*polls):
        return mock.Mock(poll=mock.Mock(side_effect=list(polls) or None, return_value=1))

    dead, restarted = proc(1), proc(None, *[1] * forward.MAX_FAILURES)
    spawned = iter([restarted] + [proc() for _ in range(forward.MAX_FAILURES)])
    procs = [("lakehouse-bi", "superset", 8088, 8088, dead)]
    with mock.patch.object(forward, "spawn", side_effect=lambda *a: next(spawned)) as spawn:
        with mock.patch.object(forward.time, "sleep"):
            forward.keep_up(procs)
    # one restart, which stays up once (that resets the count), then MAX_FAILURES - 1 more before giving up
    assert spawn.call_count == forward.MAX_FAILURES
    assert spawn.call_args.args == ("lakehouse-bi", "superset", 8088, 8088)
    out = capsys.readouterr().out
    assert out.count("forward ended, restarting") == 2 and out.count("gave up") == 1


def test_forwarding_refuses_a_port_that_already_answers():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        s.listen()
        plan = [("lakehouse-core", "trino", s.getsockname()[1], 8080)]
        with mock.patch.object(forward, "forward_plan", return_value=plan), pytest.raises(k8s.Refused, match="in use"):
            with forward.forwarding(k8s.Cluster(), ["core"]):
                pass


def namespaces(**uids) -> str:
    return json.dumps({"items": [{"metadata": {"name": n, "uid": u}} for n, u in uids.items()]})


OLD = namespaces(default="a", lakehouse="b")
RESET = namespaces(default="c")


def start_all(
    minikube_home,
    *,
    exists: bool,
    version: str = k8s.KUBERNETES_VERSION,
    after: str = OLD,
    running: bool = False,
    etcd: str = "0\n",
) -> list[list[str]]:
    """The minikube `start`, `stop` and `ssh` argv of start_minikube; `after` is what the new version lists."""
    profile = minikube_home / "profiles" / "minikube"
    if exists:
        profile.mkdir(parents=True, exist_ok=True)
        (profile / "config.json").write_text(json.dumps({"KubernetesConfig": {"KubernetesVersion": version}}))
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if "status" in argv:
            return (0, "Running", "") if running else (1, "", "")
        if "namespaces" in argv:
            upgraded = any(f"--kubernetes-version={k8s.KUBERNETES_VERSION}" in c for c in calls)
            return 0, after if upgraded or running else OLD, ""
        if "pgrep" in argv:
            return 1, etcd, ""
        return (1, "", "") if argv[0] == "docker" else (0, "", "")

    env = minikube_home.parent / "lab.env"  # an upgrade needs the env file of the install
    env.parent.mkdir(parents=True, exist_ok=True)
    env.touch()
    with mock.patch.dict("os.environ", LAKEHOUSE_ENV_FILE=str(env)):
        k8s.Cluster(runner=fake).start_minikube()
    return [c for c in calls if c[0] == "minikube" and c[3] in ("start", "stop", "ssh")]


def start(minikube_home, *, exists: bool) -> list[str]:
    return start_all(minikube_home, exists=exists)[-1]


def steps(calls) -> list[str]:
    """Each minikube call as its Kubernetes version (start), `stop` or the command run over ssh."""
    names = []
    for call in calls:
        flag = next((a for a in call if a.startswith("--kubernetes-version=")), None)
        ssh = call[6] if call[3] == "ssh" and call[5] == "sudo" else call[5] if call[3] == "ssh" else call[3]
        names.append(flag.split("=")[1] if flag else ssh)
    return names


def upgrade_record(minikube_home):
    return minikube_home / "profiles" / "minikube" / "upgrade.json"


def test_an_upgrade_removes_the_manifests_and_backs_up_etcd_before_the_new_version(minikube_home):
    calls = start_all(minikube_home, exists=True, version="v1.35.1")
    assert steps(calls) == ["v1.35.1", "rm", "pgrep", "cp", "stop", k8s.KUBERNETES_VERSION]
    assert calls[1][4:] == ["--", "sudo", "rm", "-f"] + [
        f"/etc/kubernetes/manifests/{name}.yaml"
        for name in ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler")
    ]
    assert calls[3][-2] == "/var/lib/minikube/etcd"
    assert calls[3][-1].startswith(f"/var/lib/minikube/etcd.pre-{k8s.KUBERNETES_VERSION}-")
    assert not any(a.startswith("--extra-config") for c in calls for a in c)
    assert not upgrade_record(minikube_home).exists()  # verified


def test_an_upgrade_that_lost_the_namespaces_is_refused_until_they_are_back(minikube_home):
    with pytest.raises(k8s.Refused, match=r"default, lakehouse.*etcd\.pre-.*runbooks/k8s\.md"):
        start_all(minikube_home, exists=True, version="v1.35.1", after=RESET)
    with pytest.raises(k8s.Refused, match="lost these namespaces"):  # the next make up, on the running cluster
        start_all(minikube_home, exists=True, running=True, after=RESET)
    assert start_all(minikube_home, exists=True, running=True) == []  # restored
    assert not upgrade_record(minikube_home).exists()


def test_an_interrupted_upgrade_of_a_running_cluster_is_refused(minikube_home):
    with pytest.raises(k8s.Refused):
        start_all(minikube_home, exists=True, version="v1.35.1", after=RESET)
    with pytest.raises(k8s.Refused, match="minikube stop"):
        start_all(minikube_home, exists=True, version="v1.35.1", running=True)


def test_a_running_older_cluster_is_only_told_about(minikube_home, capsys):
    assert start_all(minikube_home, exists=True, version="v1.35.1", running=True) == []
    assert "minikube stop" in capsys.readouterr().out


def test_an_etcd_that_keeps_running_stops_the_upgrade(minikube_home, monkeypatch):
    monkeypatch.setattr("kube.cluster.time.sleep", lambda _: None)
    with pytest.raises(k8s.Refused, match="etcd did not stop"):
        start_all(minikube_home, exists=True, version="v1.35.1", etcd="1\n")


@pytest.mark.parametrize("have", [k8s.KUBERNETES_VERSION, "v1.99.0"])
def test_nothing_is_removed_from_a_cluster_that_is_not_older(minikube_home, have):
    assert steps(start_all(minikube_home, exists=True, version=have)) == [k8s.KUBERNETES_VERSION]


@pytest.mark.parametrize("have", ["", "v1.37.0-rc.1"])
def test_a_cluster_of_unknown_version_is_not_started(minikube_home, have):
    with pytest.raises(k8s.Refused, match="cannot read"):
        start_all(minikube_home, exists=True, version=have)


def test_every_kubernetes_version_pin_agrees(minikube_home):
    version = k8s.KUBERNETES_VERSION
    assert f"--kubernetes-version={version}" in start(minikube_home, exists=False)
    assert f"--kubernetes-version={version}" in start(minikube_home, exists=True)  # this is what upgrades a cluster
    workflows = k8s.ROOT / ".github" / "workflows"
    assert f"-kubernetes-version {version.removeprefix('v')} " in (workflows / "ci.yml").read_text()
    assert f"KUBERNETES_VERSION: {version}\n" in (workflows / "k8s-nightly.yml").read_text()


def test_a_new_cluster_gets_a_private_key_that_is_not_printed(minikube_home, capsys):
    argv = start(minikube_home, exists=False)
    path = minikube_home / "files/var/lib/minikube/certs/lakehouse-encryption.yaml"
    assert (
        "--extra-config=apiserver.encryption-provider-config=/var/lib/minikube/certs/lakehouse-encryption.yaml" in argv
    )
    assert path.stat().st_mode & 0o777 == 0o600
    providers = json.loads(path.read_text())["resources"][0]["providers"]
    assert [next(iter(p)) for p in providers] == ["aescbc", "identity"]
    secret = providers[0]["aescbc"]["keys"][0]["secret"]
    assert len(base64.b64decode(secret)) == 32
    assert secret not in capsys.readouterr().out + " ".join(argv)


def test_an_existing_key_is_never_replaced(minikube_home):
    start(minikube_home, exists=False)
    before = encryption.key_path().read_text()
    start(minikube_home, exists=False)
    assert encryption.key_path().read_text() == before


def test_an_existing_cluster_gets_neither_flag_nor_key(minikube_home):
    argv = start(minikube_home, exists=True)
    assert not any(a.startswith("--extra-config") for a in argv)
    assert not encryption.key_path().exists()
    assert not kubelet.config_path().exists()


def test_a_new_cluster_pulls_images_in_parallel_with_a_bound(minikube_home):
    argv = start(minikube_home, exists=False)
    assert "--extra-config=kubelet.config-dir=/var/lib/minikube/kubelet.conf.d" in argv
    config = json.loads((minikube_home / "files/var/lib/minikube/kubelet.conf.d/10-parallel-pulls.conf").read_text())
    assert config["kind"] == "KubeletConfiguration"
    assert config["serializeImagePulls"] is False
    assert config["maxParallelImagePulls"] == 4


def test_up_prints_the_seconds_of_each_step(tmp_path, monkeypatch, capsys):
    up_calls(tmp_path, monkeypatch, "")
    out = capsys.readouterr().out
    steps = re.findall(r"^step (.+): \d+s$", out, re.MULTILINE)
    assert steps == ["start", "images", "release lh-core", "final wait", "total"]


def test_a_failed_step_still_prints_its_seconds(tmp_path, monkeypatch, capsys):
    c = k8s.Cluster(runner=lambda argv, stdin, timeout: (1, "", "boom"))
    with pytest.raises(k8s.Refused):
        c.up(["core"])
    assert re.findall(r"^step (.+): \d+s$", capsys.readouterr().out, re.MULTILINE) == ["start", "total"]


@pytest.mark.parametrize("delete_rc", [0, 1])
def test_reset_removes_the_key_only_with_the_cluster(tmp_path, monkeypatch, delete_rc):
    monkeypatch.setenv("CONFIRM", "yes")
    encryption.write_key()
    c = k8s.Cluster(runner=lambda argv, stdin, timeout: (delete_rc, "", "boom"))
    if delete_rc:
        with pytest.raises(k8s.Refused):
            c.reset()
    else:
        c.reset()
    assert encryption.key_path().exists() == bool(delete_rc)


@pytest.mark.parametrize("flag", ["", '"--encryption-provider-config=/var/lib/minikube/certs/x.yaml"'])
def test_up_reports_a_cluster_without_encryption_and_keeps_it(tmp_path, monkeypatch, capsys, flag):
    monkeypatch.setattr(k8s.Cluster, "guard", lambda self: None)
    monkeypatch.setattr(k8s.Cluster, "mem_total", lambda self: 64 * k8s.GIB)
    calls = []

    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if "kube-apiserver-minikube" in argv:
            return 0, f'["kube-apiserver",{flag}]', ""
        return 0, "Running" if "status" in argv else "", ""

    c = k8s.Cluster(runner=fake)
    c.sync_images = lambda *a: {}
    c.config_objects = lambda profiles: []
    c.env_file = lambda: str(tmp_path / ".env")
    (tmp_path / ".env").write_text("POLARIS_CATALOG=lake\n")
    c.trino_config = lambda path, values: path
    c.create_flags = lambda values: None
    c.root = tmp_path
    (tmp_path / "deploy/k8s/core/charts").mkdir(parents=True)
    copy_config(tmp_path)
    c.up(["core"])
    assert ("without encryption at rest" in capsys.readouterr().out) == (not flag)
    assert not any("delete" in argv for argv in calls if argv[0] == "minikube")


def etcd(*values: bytes) -> str:
    encode = lambda b: base64.b64encode(b).decode()  # noqa: E731
    kvs = [
        {"key": encode(f"/registry/secrets/lakehouse-core/s{i}".encode()), "value": encode(v)}
        for i, v in enumerate(values)
    ]
    return json.dumps({"kvs": kvs} if kvs else {})


def test_smoke_passes_when_every_secret_is_encrypted_in_etcd(tmp_path, monkeypatch, capsys):
    answers = {"etcdctl": etcd(encryption.PREFIX + b"key1:\xff\x00")}
    smoke(tmp_path, monkeypatch, answers).secrets_encrypted_in_etcd()
    assert "all 1 secrets" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("values", "message"),
    [((encryption.PREFIX + b"x", b"k8s\x00hunter2"), "1 of 2 secrets are not encrypted"), ((), "no secret of ours")],
)
def test_smoke_fails_on_a_plaintext_or_missing_secret(tmp_path, monkeypatch, values, message):
    with pytest.raises(k8s.Refused, match=message) as e:
        smoke(tmp_path, monkeypatch, {"etcdctl": etcd(*values)}).secrets_encrypted_in_etcd()
    assert "hunter2" not in str(e.value)


@pytest.mark.parametrize("found", ["", "secret/polaris-token-keys\n"])
def test_the_polaris_signing_key_is_made_once_per_cluster(found):
    applied = []

    def fake(argv, stdin, timeout):
        if "apply" in argv:
            applied.extend(json.loads(stdin)["items"])
        return 0, found if "get" in argv else "", ""

    k8s.Cluster(runner=fake).ensure_polaris_token_keys()
    if found:  # a new key would refuse every token Polaris has signed
        assert applied == []
        return
    (secret,) = applied
    assert secret["metadata"] == {"name": "polaris-token-keys", "namespace": "lakehouse-core"}
    pem = {k: base64.b64decode(v).decode() for k, v in secret["data"].items()}
    assert pem["private.pem"].startswith("-----BEGIN PRIVATE KEY-----")  # PKCS8
    assert pem["public.pem"].startswith("-----BEGIN PUBLIC KEY-----")


@pytest.mark.parametrize("found", ["", "secret/openmetadata-jwt-keys\n"])
def test_the_openmetadata_signing_key_is_made_once_per_cluster(found):
    applied = []

    def fake(argv, stdin, timeout):
        if "apply" in argv:
            applied.extend(json.loads(stdin)["items"])
        return 0, found if "get" in argv else "", ""

    k8s.Cluster(runner=fake).ensure_om_jwt_keys()
    if found:  # a new key would invalidate every token OpenMetadata has signed
        assert applied == []
        return
    (secret,) = applied
    assert secret["metadata"] == {"name": "openmetadata-jwt-keys", "namespace": "lakehouse-governance"}
    der = {k: base64.b64decode(v) for k, v in secret["data"].items()}
    assert sorted(der) == ["private_key.der", "public_key.der"]
    assert all(v[0] == 0x30 and b"-----" not in v for v in der.values())  # DER, not PEM


def test_an_upgraded_openmetadata_loses_the_admin_rights_of_its_old_admin_account():
    """#304: the SQL runs in openmetadata_db, and only where OpenMetadata has made its tables."""
    out = k8s.db_bootstrap((ROOT / "scripts" / "governance_db.sh").read_text())
    sql = out["2-openmetadata_db.sql"]
    assert "WHERE name = 'admin'" in sql and "'{isAdmin}', 'false'" in sql
    assert "WHERE to_regclass('user_entity') IS NOT NULL \\gexec" in sql


@pytest.mark.parametrize(
    ("profile", "names"),
    [("core", ["polaris", "trino-coordinator"]), ("governance", ["openmetadata"]), ("etl", [])],
)
def test_the_upstream_deployments_that_surge_past_the_quota_are_pinned_to_recreate(profile, names):
    patched = []
    k8s.Cluster(runner=lambda argv, stdin, timeout: patched.append(argv) or (0, "", "")).pin_recreate(profile)
    assert [a[a.index("deployment") + 1] for a in patched] == names
    assert all('"type":"Recreate"' in a[-1] for a in patched)


def up_runner(calls: list, namespaces: str):
    def fake(argv, stdin, timeout):
        calls.append(list(argv))
        if "namespaces" in argv:
            return 0, namespaces, ""
        return 0, "Running" if "status" in argv else "", ""

    return fake


def is_gen_env(argv: list[str]) -> bool:
    return any(a.endswith("gen_env.py") for a in argv)


def copy_config(root: Path) -> None:
    """The declared ports and settings in a throwaway checkout: `up` reads its configuration from there."""
    (root / "deploy").mkdir(exist_ok=True)
    (root / "deploy/config/flipt").mkdir(parents=True, exist_ok=True)
    for name in ("ports.toml", "settings.toml", "secrets.toml", "budgets.toml", "config/flipt/groups.toml"):
        (root / "deploy" / name).write_text((ROOT / "deploy" / name).read_text())
    (root / ".env.example").write_text((ROOT / ".env.example").read_text())


def cluster_with_charts(tmp_path, monkeypatch, namespaces: str, env: Path) -> tuple[k8s.Cluster, list]:
    calls: list = []
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(env))
    c = k8s.Cluster(runner=up_runner(calls, namespaces))
    c.root = tmp_path
    copy_config(tmp_path)
    monkeypatch.setattr(c, "guard", lambda: None)
    return c, calls


def test_up_refuses_a_missing_env_file_on_an_install_and_changes_nothing(tmp_path, monkeypatch):
    (tmp_path / "deploy/k8s/core/charts").mkdir(parents=True)
    env = tmp_path / "elsewhere.env"
    c, calls = cluster_with_charts(tmp_path, monkeypatch, "namespace/kube-system\nnamespace/lakehouse-core\n", env)
    with pytest.raises(k8s.Refused) as e:
        c.up(["core"])
    assert str(env) in str(e.value) and "LAKEHOUSE_ENV_FILE" in str(e.value)
    assert not env.exists()
    changing = {"apply", "create", "delete", "patch", "upgrade", "enable", "build"}
    assert not [a for a in calls if changing & set(a) or is_gen_env(a)]


def test_up_on_an_empty_cluster_creates_the_env_file_before_any_apply(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    c, calls = cluster_with_charts(tmp_path, monkeypatch, "namespace/default\nnamespace/kube-system\n", env)
    c.ensure_env_file()
    gen = next(a for a in calls if is_gen_env(a))
    assert gen[-2:] == ["--env", str(env)]


def test_up_runs_gen_env_on_an_existing_env_file_of_an_install(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("")
    c, calls = cluster_with_charts(tmp_path, monkeypatch, "namespace/lakehouse-core\n", env)
    c.ensure_env_file()
    assert [a for a in calls if is_gen_env(a)]


def test_up_checks_the_chart_dependencies_before_it_touches_the_cluster(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("")
    c, calls = cluster_with_charts(tmp_path, monkeypatch, "", env)
    with pytest.raises(k8s.Refused, match="make deps"):
        c.up(["core"])
    assert calls == []


def test_a_cluster_is_not_upgraded_without_the_env_file(tmp_path, monkeypatch):
    profile = encryption.minikube_home() / "profiles" / "minikube"
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "config.json").write_text(json.dumps({"KubernetesConfig": {"KubernetesVersion": "v1.30.0"}}))
    calls: list = []
    monkeypatch.setenv("LAKEHOUSE_ENV_FILE", str(tmp_path / "gone.env"))
    c = k8s.Cluster(runner=lambda argv, stdin, timeout: calls.append(list(argv)) or (0, "Stopped", ""))
    with pytest.raises(k8s.Refused, match="gone.env"):
        c.start_minikube()
    assert not [a for a in calls if "start" in a or "stop" in a]


def test_polaris_keeps_vended_credentials_for_a_minute_at_most():
    """Its cache clock stops while the VM is suspended, so a long entry outlives the credential (#420)."""
    values = yaml.safe_load((k8s.ROOT / "deploy/k8s/core/values.yaml").read_text())
    assert values["polaris"]["features"]["STORAGE_CREDENTIAL_CACHE_DURATION_SECONDS"] <= 60
