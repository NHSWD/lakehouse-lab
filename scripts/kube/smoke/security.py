"""Checks that hold for every profile: what is reachable, from outside and between pods, and who may read Secrets."""

from __future__ import annotations

import base64
import json

from .. import encryption
from ..common import NODE, NS_PREFIX, ns
from ..render import POD_SECURITY_LABELS
from .base import SmokeBase


def secret_readers(can_i_list: str) -> list[str]:
    """Rows of `kubectl auth can-i --list` that let the subject read Secrets, also by resource name or wildcard."""
    out = []
    for line in can_i_list.splitlines():
        words = line.split()
        if words and words[0] in ("secrets", "secrets.*", "*", "*.*"):
            verbs = line[line.rfind("[") + 1 :].rstrip("] ").split()
            if {"get", "list", "watch", "*"} & set(verbs):
                out.append(line.strip())
    return out


# `ok` when the allowed port opens, the forbidden name resolves and connecting to it times out (a dropped packet; a
# refused connection or a DNS failure would not show that a policy did it)
PROBE = """
timeout 5 bash -c "</dev/tcp/$1/$2" || { echo "allowed $1:$2 did not open"; exit 0; }
getent hosts "$3" >/dev/null || { echo "forbidden $3 does not resolve"; exit 0; }
timeout 5 bash -c "</dev/tcp/$3/$4"
rc=$?
[ $rc = 124 ] && echo ok || echo "forbidden $3:$4 was not dropped (exit $rc)"
"""

# exits non-zero unless the server answers UNAUTHENTICATED both times; the token is cut from the URL, never printed
SPARK_REJECTS = """
import os
from pyspark.sql import SparkSession

base = os.environ["SPARK_REMOTE"].split("/;")[0]
for label, url in (("no", base), ("a wrong", base + "/;authorization=Bearer%20wrong")):
    try:
        SparkSession.builder.remote(url).create().sql("SELECT 1").first()
    except Exception as e:
        if "UNAUTHENTICATED" not in str(e):
            raise
    else:
        raise SystemExit(f"Spark Connect answered a request with {label} token")
"""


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
            got = self.c.kubectl("-n", ns(profile), "exec", target, "--", "bash", "-c", PROBE, "bash", *args).strip()
            if got != "ok":
                self.fail(f"NetworkPolicy, from {target}: {got}")
            self.ok(f"{target} reaches {args[0]}:{args[1]} and is blocked from {args[2]}:{args[3]}")

    def spark_connect_token(self) -> None:
        """From a listed caller (any other pod would only time out in the network): no token, no answer."""
        if "etl" not in self.profiles:
            return
        self.sh("etl", "deploy/jupyterlab", SPARK_REJECTS, python=True)
        self.ok("Spark Connect refuses a listed caller without the token or with a wrong one")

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
            and any(
                "serviceAccountToken" in s
                for v in p["spec"].get("volumes", [])
                for s in v.get("projected", {}).get("sources", [])
            )
        ]
        if tokens:
            self.fail(f"ServiceAccount token mounted in {', '.join(tokens)}")
        self.ok(f"{len(ours)} namespaces enforce baseline; only Prometheus mounts an API token")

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
                if found := secret_readers(rules):
                    self.fail(f"{subject} can read secrets in {n}: {found[0]}")
        self.ok(f"none of the {len(accounts)} service accounts can get, list or watch secrets in any namespace")
