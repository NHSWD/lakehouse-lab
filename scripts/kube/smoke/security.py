"""Checks that hold for every profile: what is reachable, from outside and between pods, and who may read Secrets."""

from __future__ import annotations

import base64
import json
import re

from .. import encryption
from ..common import CERT_MANAGER, NODE, NS_PREFIX, ns
from ..render import POD_SECURITY_LABELS
from .base import SmokeBase, script

# cert-manager issues into Secrets, so its accounts read them (ADR-0015 "Cost to security"): the controller and
# cainjector all of them, the webhook only the Secret with the CA of its own certificate, not the lab CA's key
CA_HOME = ns(CERT_MANAGER)
CA_CLUSTER_READERS = {(CA_HOME, "lh-cert-manager"), (CA_HOME, "lh-cert-manager-cainjector")}
CA_WEBHOOK = (CA_HOME, "lh-cert-manager-webhook")
CA_WEBHOOK_SECRET = "lh-cert-manager-webhook-ca"


def may_read_secrets(account: tuple[str, str], namespace: str, row: str) -> bool:
    """Whether `account` may hold `row`, one of `secret_readers`, in `namespace`."""
    if account in CA_CLUSTER_READERS:
        return True
    names = re.findall(r"\[(.*?)\]", row)[-2].split()  # the columns end with [resource names] [verbs]
    return account == CA_WEBHOOK and namespace == CA_HOME and names == [CA_WEBHOOK_SECRET]


def secret_readers(can_i_list: str) -> list[str]:
    """Rows of `kubectl auth can-i --list` that let the subject read Secrets, also by resource name or wildcard.
    `update`, `patch` and `deletecollection` count: the API server answers them with the Secrets' data."""
    out = []
    for line in can_i_list.splitlines():
        words = line.split()
        if words and words[0] in ("secrets", "secrets.*", "*", "*.*"):
            verbs = line[line.rfind("[") + 1 :].rstrip("] ").split()
            if {"get", "list", "watch", "update", "patch", "deletecollection", "*"} & set(verbs):
                out.append(line.strip())
    return out


class SecuritySmoke(SmokeBase):
    def items(self, kind: str) -> list[dict]:
        return json.loads(self.c.kubectl("get", kind, "-A", "-o", "json"))["items"]

    def network_policies_enforced(self) -> None:
        """A connection no policy allows must fail: a cluster whose CNI ignores NetworkPolicy fails here."""
        probes = [("core", "deploy/trino-coordinator", ("seaweedfs-s3", "8333", "postgres", "5432"))]
        if "etl" in self.profiles:  # across namespaces: a notebook must not reach the database server
            probes.append(("etl", "deploy/jupyterlab", ("trino", "8080", "postgres", "5432")))
            # the Spark UI has no login: a Spark Connect client must not reach it (ADR-0013)
            probes.append(("etl", "deploy/jupyterlab", ("spark", "15002", "spark", "4040")))
        for profile, target, args in probes:
            got = self.c.kubectl(
                "-n", ns(profile), "exec", target, "--", "bash", "-c", script("probe.sh"), "bash", *args
            ).strip()
            if got != "ok":
                self.fail(f"NetworkPolicy, from {target}: {got}")
            self.ok(f"{target} reaches {args[0]}:{args[1]} and is blocked from {args[2]}:{args[3]}")

    def spark_connect_token(self) -> None:
        """From a listed caller (any other pod would only time out in the network): no token, no answer."""
        if "etl" not in self.profiles:
            return
        self.py("etl", "deploy/jupyterlab", script("spark_rejects.py"))
        self.ok("Spark Connect refuses a listed caller without the token or with a wrong one")

    def seaweedfs_auth(self) -> None:
        """Filer and volume HTTP need a JWT; the master's admin routes refuse every other pod (ADR-0013)."""
        got = self.sh("core", "deploy/seaweedfs-all-in-one", script("deny.sh") + script("seaweedfs_no_jwt.sh")).strip()
        if got != "done":
            self.fail(f"SeaweedFS without a JWT: {got}")
        self.ok("SeaweedFS filer and volume server refuse reads and writes without a JWT")
        probe = ["sh", "-c", script("deny.sh") + script("seaweedfs_not_listed.sh")]
        got = self.run_as("core", "polaris-catalog-init", "deploy/seaweedfs-all-in-one", probe).strip()
        if got != "done":
            self.fail(f"SeaweedFS master, from a pod like polaris-catalog-init: {got}")
        self.ok("SeaweedFS master refuses the admin routes to a listed caller")

    def dagster_login(self) -> None:
        """The webserver's login proxy refuses a listed caller without the password (ADR-0013). `make forward` and the
        other smoke checks cover the clients that pass."""
        if "etl" not in self.profiles:
            return
        command = ["python", "-c", script("dagster_no_login.py")]
        got = self.run_as("governance", "openmetadata-ingestion", "deploy/audit-writer", command).strip()
        if got != "done":
            self.fail(f"Dagster webserver, from a pod like openmetadata-ingestion: {got}")
        self.ok("Dagster webserver refuses a listed caller without the password or with a wrong one")

    def redpanda_login(self) -> None:
        """Redpanda refuses a listed caller without the account on the Kafka and the admin API (ADR-0013). The etl
        checks produce and consume with it."""
        if "etl" not in self.profiles:
            return
        got = self.py("etl", "deploy/dagster-daemon", script("redpanda_no_login.py")).strip()
        if got != "done":
            self.fail(f"Redpanda, from dagster-daemon: {got}")
        self.ok("Redpanda refuses a listed caller without a login or with a wrong one (Kafka and admin API)")

    def run_as(self, profile: str, workload: str, image_of: str, command: list[str]) -> str:
        """Run a script in a short-lived pod that NetworkPolicy takes for `workload`, whose own pods are Jobs that
        have finished. The image is the one `image_of` runs, so nothing is pulled."""
        kubectl = lambda *args, **kw: self.c.kubectl("-n", ns(profile), *args, **kw)  # noqa: E731
        image = kubectl("get", image_of, "-o", "jsonpath={.spec.template.spec.containers[0].image}").strip()
        name = "smoke-probe"
        pod = {
            "apiVersion": "v1",
            "kind": "Pod",
            "metadata": {"name": name, "labels": {"app.kubernetes.io/name": workload}},
            "spec": {
                "restartPolicy": "Never",
                "automountServiceAccountToken": False,
                "securityContext": {
                    "runAsUser": 1000,
                    "runAsNonRoot": True,
                    "seccompProfile": {"type": "RuntimeDefault"},
                },
                "containers": [
                    {
                        "name": name,
                        "image": image,
                        "command": command,
                        "resources": {"requests": {"memory": "32Mi"}, "limits": {"memory": "64Mi"}},
                        "securityContext": {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}},
                    }
                ],
            },
        }
        kubectl("delete", "pod", name, "--ignore-not-found")  # left by an interrupted run
        try:
            kubectl("apply", "-f", "-", stdin=json.dumps(pod))
            kubectl("wait", "--for=jsonpath={.status.phase}=Succeeded", f"pod/{name}", "--timeout=120s")
            return kubectl("logs", name)
        finally:
            kubectl("delete", "pod", name, "--ignore-not-found", "--wait=false")

    def not_published(self) -> None:
        """Nothing leaves the cluster except through a port-forward."""
        ours = lambda o: o["metadata"]["namespace"].startswith(NS_PREFIX)  # noqa: E731
        bad = [
            f"service {s['metadata']['name']}"
            for s in self.items("services")
            if ours(s) and (s["spec"].get("type") in ("NodePort", "LoadBalancer") or s["spec"].get("externalIPs"))
        ]
        for pod in filter(ours, self.items("pods")):
            spec = pod["spec"]
            ports = [p for c in spec["containers"] for p in c.get("ports", [])]
            if spec.get("hostNetwork") or any(p.get("hostPort") for p in ports):
                bad.append(f"pod {pod['metadata']['name']}")
        if bad:
            self.fail(f"published outside the cluster: {', '.join(bad)}")
        self.ok("no NodePort, LoadBalancer, hostPort or hostNetwork in our namespaces")

    def pod_security(self) -> None:
        """The namespaces carry the Pod Security labels, and no pod but Prometheus holds an API token."""
        ours = {
            n["metadata"]["name"]: n["metadata"].get("labels", {})
            for n in json.loads(self.c.kubectl("get", "ns", "-o", "json"))["items"]
            if n["metadata"]["name"].startswith(NS_PREFIX)
        }
        if not ours:
            self.fail("no namespace of ours found")
        unlabelled = [n for n, labels in ours.items() if not POD_SECURITY_LABELS.items() <= labels.items()]
        if unlabelled:
            self.fail(f"Pod Security labels missing on {', '.join(unlabelled)}")
        tokens = [
            f"{p['metadata']['namespace']}/{p['metadata']['name']}"
            for p in self.items("pods")
            if p["metadata"]["namespace"] in ours
            and p["spec"].get("serviceAccountName") != "prometheus"  # its scrape discovery calls the API
            and (p["metadata"]["namespace"], p["spec"].get("serviceAccountName")) not in CA_CLUSTER_READERS
            and (p["metadata"]["namespace"], p["spec"].get("serviceAccountName")) != CA_WEBHOOK
            and any(
                "serviceAccountToken" in s
                for v in p["spec"].get("volumes", [])
                for s in v.get("projected", {}).get("sources", [])
            )
        ]
        if tokens:
            self.fail(f"ServiceAccount token mounted in {', '.join(tokens)}")
        self.ok(f"{len(ours)} namespaces enforce baseline; only Prometheus and cert-manager mount an API token")

    def secrets_encrypted_in_etcd(self) -> None:
        """Read our Secrets as etcd stores them: each must be ciphertext of the configured provider."""
        pki = "/var/lib/minikube/certs/etcd"
        out = self.c.kubectl(
            "-n",
            "kube-system",
            "exec",
            f"etcd-{NODE}",
            "--",
            "etcdctl",
            f"--cacert={pki}/ca.crt",
            f"--cert={pki}/server.crt",
            f"--key={pki}/server.key",
            "get",
            f"/registry/secrets/{NS_PREFIX}",
            "--prefix",
            "-w",
            "json",  # base64 values: ciphertext is not text, and a plaintext value is never printed
        )
        kvs = json.loads(out).get("kvs", [])
        if not kvs:
            self.fail("no secret of ours found in etcd")
        plain = [
            base64.b64decode(kv["key"]).decode().removeprefix("/registry/secrets/")
            for kv in kvs
            if not base64.b64decode(kv["value"]).startswith(encryption.PREFIX)
        ]
        if plain:
            self.fail(f"{len(plain)} of {len(kvs)} secrets are not encrypted in etcd, e.g. {plain[0]}")
        self.ok(f"all {len(kvs)} secrets of our namespaces are encrypted in etcd")

    def no_secret_access(self) -> None:
        """Ask the API server what each of our service accounts may do, in every namespace."""
        namespaces = [n["metadata"]["name"] for n in json.loads(self.c.kubectl("get", "ns", "-o", "json"))["items"]]
        accounts = [
            (a["metadata"]["namespace"], a["metadata"]["name"])
            for a in self.items("serviceaccounts")
            if a["metadata"]["namespace"].startswith(NS_PREFIX)
        ]
        if not accounts:
            self.fail("no service account found in our namespaces")
        for home, name in accounts:
            subject = f"system:serviceaccount:{home}:{name}"
            groups = ("system:serviceaccounts", f"system:serviceaccounts:{home}", "system:authenticated")
            who = [f"--as={subject}", *(f"--as-group={g}" for g in groups)]
            for n in namespaces:
                rules = self.c.kubectl("auth", "can-i", "--list", *who, "-n", n)
                if "selfsubject" not in rules:
                    self.fail(f"cannot list the permissions of {subject}")
                if found := [r for r in secret_readers(rules) if not may_read_secrets((home, name), n, r)]:
                    self.fail(f"{subject} can read secrets in {n}: {found[0]}")
        self.ok(f"of {len(accounts)} service accounts only those of cert-manager can read secrets")
