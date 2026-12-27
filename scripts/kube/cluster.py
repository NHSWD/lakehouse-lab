"""Cluster: every kubectl, helm and minikube call, pinned to the minikube context, and the commands."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from . import encryption, flipt, kubelet
from .common import (
    CERT_MANAGER,
    CONTEXT,
    KUBERNETES_VERSION,
    NODE,
    ROOT,
    SUPPORTED,
    Refused,
    Runner,
    ns,
    require_minikube,
    run,
)
from .config import labconfig, labflipt
from .images import Images
from .metadata import Metadata
from .network import OWNER, network_policies
from .objects import Objects
from .render import (
    alias_map,
    budget_guard,
    render_alias,
    render_default_serviceaccount,
    render_limitrange,
    render_namespace,
    render_quota,
    repo_config,
    strip_chart_tests,
)
from .rollout import Rollout


@contextmanager
def step(name: str) -> Iterator[None]:
    """Print how long a step of `up` took, also when it fails."""
    began = time.monotonic()
    try:
        yield
    finally:
        print(f"step {name}: {time.monotonic() - began:.0f}s", flush=True)


# the CNI that enforces our NetworkPolicies (ADR-0010 s4); minikube's default for this driver and runtime, pinned
CNI = "--cni=kindnet"
MANIFESTS = "/etc/kubernetes/manifests"
CONTROL_PLANE = ("etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler")


ETCD_DATA = "/var/lib/minikube/etcd"


def version_tuple(version: str) -> tuple[int, ...] | None:
    """`v1.35.1` as numbers; None for anything else, a pre-release included."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", version)
    return tuple(int(n) for n in match.groups()) if match else None


def profile_version(config: Path) -> str:
    """The Kubernetes version minikube saved for the profile, or an empty string."""
    if not config.exists():
        return ""
    return json.loads(config.read_text()).get("KubernetesConfig", {}).get("KubernetesVersion") or ""


def env_digests(objs: Sequence[dict]) -> dict[str, dict[str, str]]:
    """namespace -> `Kind/name` -> hash of the data, for every ConfigMap and Secret `up` renders."""
    digests: dict[str, dict[str, str]] = {}
    for o in objs:
        data = json.dumps(o.get("data"), sort_keys=True).encode()
        digests.setdefault(o["metadata"]["namespace"], {})[f"{o['kind']}/{o['metadata']['name']}"] = hashlib.sha256(
            data
        ).hexdigest()
    return digests


def env_sources(container: dict) -> Iterator[str]:
    """`Kind/name` of every ConfigMap and Secret the container's environment is read from."""
    refs = [(e, "configMapRef", "secretRef") for e in container.get("envFrom", [])]
    refs += [(e.get("valueFrom", {}), "configMapKeyRef", "secretKeyRef") for e in container.get("env", [])]
    for ref, config_map, secret in refs:
        if config_map in ref:
            yield f"ConfigMap/{ref[config_map]['name']}"
        if secret in ref:
            yield f"Secret/{ref[secret]['name']}"


# mounted code that its process reads only at start: the kubelet updates the file, the process never reads it again
CODE_CONFIGMAPS = (
    "ai-code",
    "audit-writer-code",
    "dagster-proxy",
    "flipt-config",
    "polaris-console",
    "portal",
    "spark-scripts",
)


def volume_sources(spec: dict) -> Iterator[str]:
    """`Kind/name` of every mounted volume whose change the pod sees only after it is replaced: each Secret, and the
    ConfigMaps in CODE_CONFIGMAPS."""
    for volume in spec.get("volumes", []):
        if "secret" in volume:
            yield f"Secret/{volume['secret']['secretName']}"
        if volume.get("configMap", {}).get("name") in CODE_CONFIGMAPS:
            yield f"ConfigMap/{volume['configMap']['name']}"


def prometheus_checksum(objs: Sequence[dict]) -> str:
    data = next(o["data"] for o in objs if o["metadata"]["name"] == "lh-obs-prometheus-config")
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


SURGING = {"core": ("polaris", "trino-coordinator"), "governance": ("openmetadata",)}
# the Jobs that are no Helm hook: `helm upgrade` leaves a finished one as it is, so a changed script would not run, and
# it rejects a changed pod template (the field is immutable)
SETUP_JOBS = {"core": ("polaris-bootstrap", "polaris-catalog-init")}


class Cluster(Images, Metadata, Objects, Rollout):
    def __init__(self, runner: Runner = run, root: Path = ROOT):
        self.run, self.root = runner, root
        self._budgets: dict | None = None
        self.connect = labflipt.connect

    @property
    def budgets(self) -> dict:
        """deploy/budgets.toml with what Flipt holds (ADR-0018)."""
        if self._budgets is None:
            try:
                self._budgets = labflipt.budgets(self.root)
            except ValueError as e:
                raise Refused(str(e)) from e
        return self._budgets

    def ask_flipt_again(self) -> None:
        labflipt.forget()
        self._budgets = None

    # every external command goes through one of these three, each pinned to the minikube context
    def kubectl(self, *args: str, stdin: str | None = None, timeout: int = 900) -> str:
        rc, out, err = self.run(["kubectl", "--context", CONTEXT, *args], stdin, timeout)
        if rc:
            raise Refused(f"kubectl {' '.join(args[:4])}: {err.strip()[-400:] or out.strip()[-400:]}")
        return out

    def restart_pods(self, namespace: str, images: Sequence[str], env: set[str]) -> None:
        """Replace the pods that run a rebuilt image, read changed env or mount a changed Secret or code: `helm upgrade`
        changes nothing for any of these, because the image tag and the ConfigMap or Secret name stay the same.

        Deleting them, unlike `rollout restart`, never surges a second pod: under the namespace quota a surge pod
        keeps a deleted StatefulSet pod from being recreated, and `up` deadlocks.
        """
        pods = json.loads(self.kubectl("-n", namespace, "get", "pods", "-o", "json"))["items"]
        stale = [
            pod["metadata"]["name"]
            for pod in pods
            if any(o["kind"] in ("ReplicaSet", "StatefulSet") for o in pod["metadata"].get("ownerReferences", []))
            and (
                any(
                    c["image"] in images or not env.isdisjoint(env_sources(c))
                    for c in pod["spec"].get("initContainers", []) + pod["spec"]["containers"]
                )
                or not env.isdisjoint(volume_sources(pod["spec"]))
            )
        ]
        if not stale:
            return
        self.kubectl("-n", namespace, "delete", "pod", *stale, "--wait=true")
        # `up` must not return while pods are being replaced: a port forward would find none running
        for name in self.kubectl("-n", namespace, "get", "deployment,statefulset", "-o", "name").split():
            self.kubectl("-n", namespace, "rollout", "status", name, "--timeout=10m")

    def pin_recreate(self, profile: str) -> None:
        """Upstream polaris, trino and openmetadata charts roll with a surge pod; one more pod exceeds the quota. Use
        Recreate."""
        patch = '{"spec":{"strategy":{"type":"Recreate","rollingUpdate":null}}}'
        for name in SURGING.get(profile, ()):
            try:
                self.kubectl("-n", ns(profile), "patch", "deployment", name, "--type=merge", "-p", patch)
            except Refused:
                pass  # not installed yet

    def upgrade_setup_jobs(self, upgrade: Sequence[str], images: Sequence[str], env: set[str]) -> None:
        """Upgrade an installed core release and run its setup Jobs again, so that a changed script, spec or setting
        takes effect. Every time, not only after a change: a record of the last run would be this checkout's alone.

        The Jobs are deleted first, and helm creates them again. catalog-init is left out until the pods are replaced,
        so that it runs once and against the new ones.
        """
        namespace = ns("core")
        jobs = [f"job/{name}" for name in SETUP_JOBS["core"]]
        self.kubectl("-n", namespace, "delete", *jobs, "--ignore-not-found", "--wait=true")
        self.helm(*upgrade, "--set", "workloads.polaris-catalog-init.enabled=false")
        self.pin_recreate("core")
        if images or env:
            self.restart_pods(namespace, images, env)
        self.helm(*upgrade)
        # here, not only at the end of `up`: the later releases' pods need the catalog as this run leaves it
        self.kubectl("-n", namespace, "wait", "--for=condition=complete", "job/polaris-catalog-init", "--timeout=10m")

    def read_flipt(self) -> labflipt.Reading:
        """Ask Flipt afresh and refuse what it holds wrong, before anything in the cluster changes."""
        self.ask_flipt_again()
        try:
            found = labflipt.reading(self.root)
            _ = self.budgets
            self.values()
            for line in labflipt.differences(self.root, found):
                print(f"flipt: {line}")
        except ValueError as e:
            raise Refused(str(e)) from e
        return found

    def flipt_volume_kept(self) -> bool:
        """True if an earlier Flipt left its volume: what it holds replaces the files once it runs again."""
        claim = "flipt-data-flipt-0"
        return bool(self.kubectl("-n", ns("core"), "get", "pvc", claim, "--ignore-not-found", "-o", "name").strip())

    def moved_ports(self, values: dict[str, str], record: dict) -> tuple[dict[str, str], dict[str, str]]:
        """(every host port of this `up`, those that differ from the last one), whatever set them."""
        defaults = labflipt.port_values(self.root)["host"]
        now = {name: values[name] for name in defaults}
        before = record.get("ports", defaults)
        return now, {name: v for name, v in now.items() if before.get(name, defaults[name]) != v}

    def check_moved_ports(self, record: dict) -> None:
        """A host port that moved since the last `up` must be free, or held by this lab's own forward."""
        _, moved = self.moved_ports(self.values(), record)
        if not moved:
            return
        import config_page  # it imports this module, so not at the top

        ports = config_page.Ports(self.root, Path(self.env_file()))
        for name, value in moved.items():
            row = name.removeprefix("PORT_").lower().replace("_", "-")
            if reason := ports.held(row, int(value)):
                raise Refused(f"{name}={value}: {reason}. Free it, or change the port in the Flipt UI")

    def create_flags(self, values: dict[str, str]) -> None:
        """Every setting, flag, port and budget value of deploy/ that Flipt does not have yet (ADR-0018)."""
        try:
            with self.connect(int(values["CPORT_FLIPT"])) as base:
                request = labflipt.http_request(base, values.get("FLIPT_API_TOKEN", ""))
                created = flipt.create_flags(request, self.root)
        except (labflipt.Unreachable, ValueError) as e:
            raise Refused(f"cannot create the flags in Flipt: {e}") from e
        print(f"flags: created {', '.join(created)}" if created else "flags: all exist, no value changed")

    def apply_ports(self, profiles: Sequence[str], values: dict[str, str], record: dict) -> None:
        """After a host port moved: give Keycloak the new sign-in addresses, and say to restart `make forward`."""
        if "governance" not in profiles:
            return
        now, moved = self.moved_ports(values, record)
        if not moved:
            return
        self.update_realm()
        record["ports"] = now
        self.save_rollout(record)
        print("up: host ports changed: restart make forward (Ctrl-C, then run it again)")

    def update_realm(self) -> None:
        import config_page  # it imports this module, so not at the top

        ports = config_page.Ports(self.root, Path(self.env_file()))
        config_page.Apply(ports, cluster=self).apply_realm()

    def helm(self, *args: str, timeout: int = 1200) -> str:
        rc, out, err = self.run(["helm", "--kube-context", CONTEXT, *args], None, timeout)
        if rc:
            raise Refused(f"helm {' '.join(args[:3])}: {err.strip()[-600:]}")
        return out

    def minikube(self, *args: str, timeout: int = 900) -> str:
        rc, out, err = self.run(["minikube", "-p", CONTEXT, *args], None, timeout)
        if rc:
            raise Refused(f"minikube {' '.join(args[:3])}: {err.strip()[-400:] or out.strip()[-400:]}")
        return out

    def guard(self) -> None:
        rc, out, _ = self.run(["kubectl", "config", "get-contexts", "-o", "name"], None, 30)
        contexts = out.split() if rc == 0 else []
        nodes: list[str] = []
        if CONTEXT in contexts:
            rc, out, _ = self.run(
                ["kubectl", "--context", CONTEXT, "get", "nodes", "-o", "name", "--request-timeout=10s"], None, 30
            )
            nodes = [n.removeprefix("node/") for n in out.split()] if rc == 0 else []
        require_minikube(contexts, nodes)

    def apply(self, *objs: dict) -> None:
        # server-side: the rag-corpus ConfigMap is larger than the 256 KiB annotation client-side apply would add
        if not objs:  # core alone has no cross-namespace aliases, and kubectl rejects an empty List
            return
        self.kubectl(
            "apply",
            "--server-side",
            "--force-conflicts",
            "--field-manager=lakehouse-k8s",
            "-f",
            "-",
            stdin=json.dumps({"apiVersion": "v1", "kind": "List", "items": list(objs)}),
        )

    def ensure_ca(self, attempts: int = 60) -> None:
        """Apply the CA of ADR-0015 and wait until the ClusterIssuer can sign. The webhook refuses requests for a while
        after its pod is ready, until it has a certificate and the API server knows its CA."""
        path = self.root / "deploy" / "k8s" / CERT_MANAGER / "ca.yaml"
        args = ("apply", "--server-side", "--force-conflicts", "--field-manager=lakehouse-k8s", "-f", str(path))
        for left in reversed(range(attempts)):
            try:
                self.kubectl(*args)
                break
            except Refused:
                if not left:
                    raise
                time.sleep(2)
        wait = ("wait", "--for=condition=Ready", "--timeout=5m")
        self.kubectl("-n", ns(CERT_MANAGER), *wait, "certificate/lakehouse-ca")
        self.kubectl(*wait, "clusterissuer/lakehouse-ca")

    def ensure_trino_certificate(self) -> str:
        """Apply Trino's Certificate, wait for it and give the host the CA; returns the CA certificate."""
        path = self.root / "deploy" / "k8s" / CERT_MANAGER / "trino.yaml"
        self.kubectl("apply", "--server-side", "--force-conflicts", "--field-manager=lakehouse-k8s", "-f", str(path))
        self.kubectl("-n", ns("core"), "wait", "--for=condition=Ready", "--timeout=5m", "certificate/trino")
        return self.write_host_ca()

    def mem_total(self) -> int:
        node = json.loads(self.kubectl("get", "node", NODE, "-o", "json"))
        v = node["status"]["capacity"]["memory"]
        return int(v[:-2]) * 1024 if v.endswith("Ki") else int(v)

    def env_file(self) -> str:
        return os.environ.get("LAKEHOUSE_ENV_FILE") or str(self.root / ".env")

    def values(self) -> dict[str, str]:
        """The configuration of an install: its env file over deploy/ports.toml and deploy/settings.toml."""
        if not Path(self.env_file()).exists():
            raise self.missing_env_file("its secrets are needed")
        try:
            return labconfig.load(self.root, Path(self.env_file()))
        except ValueError as e:
            raise Refused(str(e)) from e

    def ports(self) -> dict:
        """deploy/ports.toml with the host ports Flipt holds; no env file is needed."""
        try:
            values = labconfig.load(self.root, Path(self.env_file()))
        except ValueError as e:
            raise Refused(str(e)) from e
        return labconfig.port_tables(self.root, values)

    def missing_env_file(self, why: str) -> Refused:
        return Refused(
            f"no env file at {os.path.abspath(self.env_file())}, and {why}. Nothing in the cluster was changed. Set "
            "LAKEHOUSE_ENV_FILE to the env file that installed it (by default .env in that checkout), then run make up "
            "again. If that file is lost: `make env` writes one with new random values, which the passwords already in "
            "the data volumes will not match; `make reset CONFIRM=yes` starts over and destroys all data."
        )

    def ensure_env_file(self) -> None:
        """Create the env file, or add what it lacks. A missing one next to an install is refused: its new random values
        would replace those the install's data was created with. `make down` keeps the namespaces, so they count."""
        if not Path(self.env_file()).exists():
            existing = self.kubectl("get", "namespaces", "-o", "name").split()
            if any(f"namespace/{ns(p)}" in existing for p in SUPPORTED):
                raise self.missing_env_file("this cluster already has an install")
        script = self.root / "scripts" / "gen_env.py"
        rc, out, err = self.run([sys.executable, "-I", str(script), "--env", self.env_file()], None, 120)
        print(out + err, end="", flush=True)
        if rc:
            raise Refused(f"cannot prepare the env file {os.path.abspath(self.env_file())}")
        if Path(self.env_file()).exists():
            self.values()  # an unknown name or a flag value that is not allowed is refused here

    def check_env_file(self) -> None:
        """An env file that holds more than secrets is refused."""
        try:
            labconfig.env_secrets(self.root, Path(self.env_file()))
        except ValueError as e:
            raise Refused(str(e)) from e

    def check_chart_dependencies(self, profiles: Sequence[str]) -> None:
        if not all((self.root / "deploy" / "k8s" / p / "charts").is_dir() for p in profiles):
            raise Refused("chart dependencies are missing: run make deps")

    # ---- commands ----

    def node_cpus(self) -> int:
        """`[k8s] node_cpus`, capped at Docker's CPU count: minikube refuses to ask for more (4 on the CI runner)."""
        want = self.budgets["k8s"]["node_cpus"]
        rc, out, _ = self.run(["docker", "info", "--format", "{{.NCPU}}"], None, 30)
        have = out.strip()
        return min(want, int(have)) if rc == 0 and have.isdigit() and int(have) > 0 else want

    def start_minikube(self) -> None:
        rc, out, _ = self.run(["minikube", "-p", CONTEXT, "status", "-f", "{{.Host}}"], None, 60)
        config = encryption.minikube_home() / "profiles" / CONTEXT / "config.json"
        record = config.with_name("upgrade.json")  # exists from just before an upgrade until it is verified
        version = profile_version(config)
        have, want = version_tuple(version), version_tuple(KUBERNETES_VERSION)
        older = have is not None and have < want
        if rc == 0 and out.strip() == "Running":
            if record.exists():
                if older:
                    raise Refused("a Kubernetes upgrade was interrupted: run `minikube stop`, then make up again")
                self.check_upgrade(record)
            elif older:
                print(f"minikube runs Kubernetes {version}: `minikube stop`, then make up upgrades it")
            return
        create = not config.exists()
        if older and not Path(self.env_file()).exists():  # the upgrade changes the cluster before it can be looked into
            raise self.missing_env_file("this cluster exists and would be upgraded")
        if create:  # an existing cluster keeps the flags it was created with: passing any here would drop the others
            encryption.write_key()
            kubelet.write_config()
        elif have is None:
            raise Refused(f"cannot read the cluster's Kubernetes version ({version!r}) from {config}; not starting it")
        cpus = self.node_cpus() if create else None  # an existing cluster keeps the CPUs it was created with
        if older:
            self.prepare_upgrade(version, cpus, record)
        self.boot(KUBERNETES_VERSION, cpus, [CNI, encryption.EXTRA_CONFIG, kubelet.EXTRA_CONFIG] if create else [])
        if record.exists():
            self.check_upgrade(record)

    def boot(self, version: str, cpus: int | None, extra: Sequence[str] = ()) -> None:
        print(f"starting minikube (docker driver, Kubernetes {version})", flush=True)
        self.minikube(
            "start",
            "--driver=docker",
            *([f"--cpus={cpus}"] if cpus else []),
            "--memory=no-limit",
            f"--kubernetes-version={version}",
            "--wait=all",
            *extra,
            timeout=1200,
        )

    def prepare_upgrade(self, have: str, cpus: int | None, record: Path) -> None:
        """Remove the control plane's static pod manifests, so the new kubelet never starts the old ones; back up etcd.

        Without the removal it does, minikube replaces them under it, etcd never comes back, and minikube resets the
        cluster: every Kubernetes object is lost, and minikube still exits 0 (ADR-0012). `minikube start` writes new
        manifests. `record` lets `check_upgrade` detect a reset that happens anyway.
        """
        print(f"upgrading Kubernetes {have} to {KUBERNETES_VERSION}", flush=True)
        self.boot(have, cpus)  # the node must run for its files to be changed
        namespaces = self.namespace_uids()
        self.minikube("ssh", "--", "sudo", "rm", "-f", *[f"{MANIFESTS}/{n}.yaml" for n in CONTROL_PLANE])
        self.wait_for_no_etcd()  # a copy of a running etcd's files may not be usable
        backup = f"{ETCD_DATA}.pre-{KUBERNETES_VERSION}-{int(time.time())}"  # never overwrites an earlier one
        self.minikube("ssh", "--", "sudo", "cp", "-a", ETCD_DATA, backup)
        print(f"etcd data copied to {backup} inside the node", flush=True)
        if not record.exists():  # after an interrupted attempt, the first record is the one to compare with
            record.write_text(json.dumps({"from": have, "backup": backup, "namespaces": namespaces}))
        self.minikube("stop", timeout=300)

    def namespace_uids(self) -> dict[str, str]:
        items = json.loads(self.kubectl("get", "namespaces", "-o", "json"))["items"]
        return {i["metadata"]["name"]: i["metadata"]["uid"] for i in items}

    def wait_for_no_etcd(self, attempts: int = 60) -> None:
        for _ in range(attempts):
            # pgrep exits 1 when it counts 0; any other output, a failed ssh included, means "not known to be gone"
            _, out, _ = self.run(["minikube", "-p", CONTEXT, "ssh", "--", "pgrep", "-xc", "etcd"], None, 60)
            if out.strip() == "0":
                return
            time.sleep(2)
        raise Refused("etcd did not stop, so it was not backed up: run `minikube stop`, then make up again")

    def check_upgrade(self, record: Path) -> None:
        """Refuse to go on if namespaces that existed before the upgrade are gone: minikube reset the cluster."""
        before = json.loads(record.read_text())
        now = self.namespace_uids()
        lost = sorted(n for n, uid in before["namespaces"].items() if now.get(n) != uid)
        if lost:
            raise Refused(
                f"the upgrade from Kubernetes {before['from']} lost these namespaces: {', '.join(lost)}. Nothing else "
                f"was changed. The etcd data from before is in {before['backup']} inside the node: restore it as in "
                f'docs/runbooks/k8s.md, "Kubernetes version". Do not run make reset. (Record: {record})'
            )
        record.unlink()

    def secrets_encrypted(self) -> bool:
        """Whether the running apiserver was started with the encryption configuration."""
        command = self.kubectl(
            "-n", "kube-system", "get", "pod", f"kube-apiserver-{NODE}", "-o", "jsonpath={.spec.containers[0].command}"
        )
        return f"--{encryption.FLAG}=" in command

    def enable_metrics(self) -> None:
        """metrics-server (a minikube addon, off on a new cluster): `kubectl top` and the RAM checks read it."""
        self.minikube("addons", "enable", "metrics-server", timeout=300)

    def up(self, profiles: Sequence[str]) -> None:
        with step("total"):
            installed = self._up(profiles)
        print("up: " + ", ".join(installed))

    def _up(self, profiles: Sequence[str]) -> Sequence[str]:
        """Returns the profiles it installed."""
        with step("start"):
            self.check_chart_dependencies(profiles)
            self.check_env_file()  # before anything changes
            self.start_minikube()
            self.guard()
            self.ensure_env_file()  # before anything in the cluster changes
            found = self.read_flipt()  # again: a stopped minikube has just started
            self.enable_metrics()
        if not self.secrets_encrypted():
            print(
                "WARNING: this cluster was created without encryption at rest: Kubernetes Secrets are stored in plain "
                "text in etcd. It is kept as it is. To encrypt, delete and recreate it: make reset CONFIRM=yes "
                "(destroys all its data and .env)."
            )
        # after `make down` the volume of Flipt may hold other ports and budgets than the files, which are all that
        # can be read until Flipt runs again: nothing is refused on the files' values then
        unread = found.state == "absent" and self.flipt_volume_kept()
        if not unread:
            budget_guard(profiles, self.budgets, self.mem_total())
            self.check_moved_ports(self.read_rollout())
        self.apply(
            *[
                o
                for p in profiles
                for o in (
                    render_namespace(p),
                    render_default_serviceaccount(p),
                    render_quota(p, self.budgets),
                    render_limitrange(p, self.budgets),
                )
            ]
        )
        # also for namespaces of an earlier `up` with more profiles, so their rules do not go stale
        existing = self.kubectl("get", "namespaces", "-o", "name").split()
        policies = network_policies([p for p in SUPPORTED if p in profiles or f"namespace/{ns(p)}" in existing])
        self.apply(*policies)  # before the releases, so no pod ever starts unprotected
        self.ensure_om_jwt_keys()
        self.ensure_polaris_token_keys()
        with step("images"):
            record = self.read_rollout()
            built = self.sync_images(profiles, record)
        objs = self.config_objects(profiles)
        digests = env_digests(objs)
        # forget what is about to change before it changes: if this `up` fails, the next one still replaces the pods,
        # also when it comes from a checkout that holds the old values
        for namespace, started in record["env"].items():
            new = digests.get(namespace, {})
            record["env"][namespace] = {name: d for name, d in started.items() if new.get(name, d) == d}
        self.save_rollout(record)
        self.apply(*objs)
        self.apply(*[render_alias(n, o, p) for p, names in alias_map(profiles).items() for n, o in names.items()])
        catalog = self.root / "deploy/config/trino/catalog/catalog.properties.tmpl"
        values = self.values()
        for p in profiles:
            chart = self.root / "deploy" / "k8s" / p
            self.refresh_lib(chart)
            args = ["upgrade", "--install", f"lh-{p}", str(chart), "-n", ns(p), "--wait", "--timeout", "20m"]
            if p == "core":
                args += ["--set-file", f"trino.catalogs.{values['POLARIS_CATALOG']}={catalog}"]
                # subPath mounts into the chart's read-only /etc/trino fail on the node (runc "not a directory"): ship
                # every file in the chart's own ConfigMap instead (a same-named key overrides the generated one).
                t = self.root / "deploy/config/trino"
                for key, src in (
                    ("config\\.properties", self.trino_config(t / "config.properties", values)),
                    ("jvm\\.config", t / "jvm.config"),
                    ("node\\.properties", t / "node.properties"),
                    ("access-control\\.properties", t / "access-control.properties"),
                    ("rules\\.json", t / "rules.json"),
                    ("http-event-listener\\.properties", t / "http-event-listener.properties"),
                ):
                    args += ["--set-file", f"trino.coordinator.additionalConfigFiles.{key}={src}"]
            if p == "obs":
                # Prometheus reads its config and the kubelet certificate at start: a change must replace the pod
                checksum = prometheus_checksum(objs)
                args += ["--set-string", f"prometheus.server.podAnnotations.checksum/config={checksum}"]
            with step(f"release lh-{p}"):
                self.pin_recreate(p)  # before: an upgrade would otherwise surge a pod past the namespace quota
                now = digests.get(ns(p), {})
                stale = {name for name, digest in now.items() if record["env"].get(ns(p), {}).get(name) != digest}
                changed = [tag for tag, i in built.items() if record["images"].get(ns(p), {}).get(tag) != i]
                installed = bool(self.helm("list", "-n", ns(p), "-q").strip())
                if installed and p == "core":
                    self.upgrade_setup_jobs(args, changed, stale)
                else:
                    self.helm(*args)
                    self.pin_recreate(p)
                    if installed and (changed or stale):  # a new release starts its pods on these images and env
                        self.restart_pods(ns(p), changed, stale)
                # only now: after a failed `up`, the next one still replaces the pods
                record["env"].setdefault(ns(p), {}).update(now)
                record["images"].setdefault(ns(p), {}).update(built)
                self.save_rollout(record)
                if p == "core":
                    self.create_flags(values)
                    if found.state == "absent":
                        # a volume kept by `make down` may hold other values than the files: only now readable
                        before = values, self.budgets
                        self.ask_flipt_again()
                        if (self.values(), self.budgets) != before:
                            print("flags: Flipt held other values than the files: applying them")
                            return self._up(profiles)
                        if unread:  # Flipt holds what the files say: check that now, before the other releases
                            budget_guard(profiles, self.budgets, self.mem_total())
                            self.check_moved_ports(self.read_rollout())
                if p == CERT_MANAGER:
                    self.ensure_ca()
                    trust = self.trust_objects(profiles, self.ensure_trino_certificate())
                    # as above: forget first, so that a failed `up` still replaces the clients of a changed CA
                    for namespace, new in env_digests(trust).items():
                        started = record["env"].get(namespace, {})
                        record["env"][namespace] = {n: d for n, d in started.items() if new.get(n, d) == d}
                        digests.setdefault(namespace, {}).update(new)
                    self.save_rollout(record)
                    self.apply(*trust)
        with step("final wait"):
            self.kubectl(
                "-n",
                ns("core"),
                "wait",
                "--for=condition=complete",
                "job/polaris-bootstrap",
                "job/polaris-catalog-init",
                "--timeout=10m",
            )
        self.remove_shared_secrets(profiles)
        self.apply_ports(profiles, values, record)
        # only now: until the releases are upgraded, pods of a renamed workload still need their old policy
        # not where a release was left as it is: its pods may run under a name the current policies no longer have
        prunable = [ns(p) for p in SUPPORTED if p in profiles or self.has_no_release(p)]
        self.prune_network_policies(prunable, keep=policies)
        return profiles

    def has_no_release(self, profile: str) -> bool:
        """True only if helm says so: a failed or timed-out question counts as "there may be one"."""
        argv = ["helm", "--kube-context", CONTEXT, "status", f"lh-{profile}", "-n", ns(profile)]
        rc, _, err = self.run(argv, None, 60)
        return rc != 0 and "release: not found" in err

    def prune_network_policies(self, namespaces: Sequence[str], keep: Sequence[dict] = ()) -> None:
        """Delete the policies this project owns (label `OWNER`) in `namespaces`, except those in `keep`."""
        kept = {(o["metadata"]["namespace"], o["metadata"]["name"]) for o in keep}
        out = self.kubectl(
            "get",
            "networkpolicy",
            "-A",
            "-l",
            f"{OWNER}=true",
            "-o",
            'jsonpath={range .items[*]}{.metadata.namespace} {.metadata.name}{"\\n"}{end}',
        )
        for namespace, name in (line.split() for line in out.splitlines() if line.strip()):
            if namespace in namespaces and (namespace, name) not in kept:
                self.kubectl("-n", namespace, "delete", "networkpolicy", name, "--ignore-not-found")

    def remove_shared_secrets(self, profiles: Sequence[str]) -> None:
        """Delete what earlier installs still hold: the all-keys `lakehouse-secrets`, and `trino-tls`, the Trino key
        pair from before cert-manager. A release this `up` did not upgrade still reads them, so it keeps them."""
        for p in SUPPORTED:
            if p not in profiles and self.helm("list", "-n", ns(p), "-q").strip():
                continue
            self.kubectl("-n", ns(p), "delete", "secret", "lakehouse-secrets", "trino-tls", "--ignore-not-found")

    def refresh_lib(self, chart: Path) -> None:
        """Package deploy/k8s/lib into `chart` again: helm renders that copy, not the source, and the version of the
        library never changes, so a copy from an earlier `make deps` would stay in use."""
        self.helm("package", str(self.root / "deploy/k8s/lib"), "--destination", str(chart / "charts"))

    def deps(self) -> None:
        charts = [self.root / "deploy/k8s" / p / "Chart.yaml" for p in SUPPORTED]
        with tempfile.TemporaryDirectory() as tmp:
            repos = Path(tmp) / "repositories.yaml"
            repos.write_text(repo_config(charts))
            for p in SUPPORTED:
                rc, _, err = self.run(
                    [
                        "helm",
                        "dependency",
                        "build",
                        str(self.root / "deploy/k8s" / p),
                        "--repository-config",
                        str(repos),
                        "--repository-cache",
                        str(Path(tmp) / "cache"),
                    ],
                    None,
                    600,
                )
                if rc:  # the lock may be older than a library change; update re-resolves the file:// dependency
                    rc, _, err = self.run(
                        [
                            "helm",
                            "dependency",
                            "update",
                            str(self.root / "deploy/k8s" / p),
                            "--repository-config",
                            str(repos),
                            "--repository-cache",
                            str(Path(tmp) / "cache"),
                        ],
                        None,
                        600,
                    )
                if rc:
                    raise Refused(f"helm dependency {p}: {err.strip()[-400:]}")
                for archive in (self.root / "deploy/k8s" / p / "charts").glob("*.tgz"):
                    strip_chart_tests(archive)
        print("deps: charts fetched")

    def down(self, profiles: Sequence[str] = SUPPORTED) -> None:
        self.guard()
        for p in reversed(profiles):
            rc, _, _ = self.run(["helm", "--kube-context", CONTEXT, "status", f"lh-{p}", "-n", ns(p)], None, 60)
            if rc == 0:
                # wait for the pods too, so a following `up` finds the quota free
                self.helm("uninstall", f"lh-{p}", "-n", ns(p), "--cascade", "foreground", "--wait")
        self.prune_network_policies([ns(p) for p in profiles])  # after the pods are gone
        print("down: releases and network policies removed (volumes, namespaces and secrets are kept)")

    def reset(self) -> None:
        if os.environ.get("CONFIRM") != "yes":
            raise Refused("refusing: this deletes the minikube cluster and all its data; rerun with CONFIRM=yes")
        self.minikube("delete")
        encryption.key_path().unlink(missing_ok=True)  # `minikube delete` leaves ~/.minikube/files alone
        kubelet.config_path().unlink(missing_ok=True)
        print("reset: minikube cluster and its etcd encryption key deleted")

    def doctor(self) -> list[str]:
        problems = []
        for tool in ("docker", "kubectl", "helm", "minikube", "kustomize"):
            rc, _, _ = self.run(["which", tool], None, 10)
            if rc:
                problems.append(f"{tool} is not installed")
        rc, out, _ = self.run(["docker", "run", "--rm", "alpine:3", "df", "-k", "/"], None, 120)
        if rc == 0:
            try:
                free_kb = int(out.strip().splitlines()[-1].split()[3])
                need = self.budgets["k8s"]["min_free_disk_gb"]
                if free_kb / 1e6 < need:
                    problems.append(f"Docker VM has {free_kb / 1e6:.0f} GB free, need {need} GB")
            except ValueError, IndexError:
                pass
        return problems
