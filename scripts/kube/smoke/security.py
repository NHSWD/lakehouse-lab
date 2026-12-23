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

# prints `done` alone when every request is refused with 401
DENY = """
deny() {
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 "$@") || true
  [ "$code" = 401 ] || echo "$* answered $code"
}
"""

# run in the SeaweedFS pod, whose loopback the IP white list trusts: what is refused here needs a JWT
SEAWEEDFS_NO_JWT = (
    DENY
    + """
deny http://127.0.0.1:8888/
deny -X DELETE http://127.0.0.1:8888/lakehouse-smoke-probe
deny http://127.0.0.1:8080/999999,0100000000
deny -d x http://127.0.0.1:8080/999999,0100000000
echo done
"""
)

# run in a pod the NetworkPolicy admits to the master; the status route shows that the network lets it through
SEAWEEDFS_NOT_LISTED = (
    DENY
    + """
status=http://seaweedfs:9333/cluster/status
for i in $(seq 30); do curl -sf -o /dev/null -m 2 $status && break; sleep 1; done
curl -sf -o /dev/null -m 5 $status || { echo "cannot reach $status"; exit 0; }
deny http://seaweedfs:9333/dir/assign
deny "http://seaweedfs:9333/col/delete?collection=lakehouse-smoke-probe"
echo done
"""
)


# run in a pod the NetworkPolicy admits to the webserver; /server_info is open and shows that the network lets it
# through. The last two paths only look like /server_info after nginx has decoded them. Prints `done` alone when every
# request is refused.
DAGSTER_NO_LOGIN = """python - <<'EOF'
import base64, time, urllib.error, urllib.request

def ask(path, headers={}, data=None):
    req = urllib.request.Request("http://dagster-webserver:3000" + path, data=data, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""

for attempt in range(30):
    try:
        ask("/server_info")
        break
    except OSError:
        time.sleep(1)
if ask("/server_info")[0] != 200:
    raise SystemExit(print("cannot reach /server_info"))
query = b'{"query": "{ version }"}'
json_type = {"Content-Type": "application/json"}
wrong = {"Authorization": "Basic " + base64.b64encode(b"dagster:wrong").decode()}
for label, path, headers, data in (
    ("the UI without a login", "/", {}, None),
    ("GraphQL without a login", "/graphql", json_type, query),
    ("a wrong token", "/graphql", {**json_type, "Dagster-Cloud-Api-Token": "wrong"}, query),
    ("a wrong password", "/graphql", {**json_type, **wrong}, query),
):
    status = ask(path, headers, data)[0]
    if status != 401:
        print(f"{label}: answered {status}")
for path in ("/graphql/..%2fserver_info", "/logs/x%2f..%2f..%2fserver_info"):
    status, body = ask(path)
    if status != 401 and "dagster_version" not in body:
        print(f"{path} reached another route")
print("done")
EOF
"""


# run in dagster-daemon, which both ports admit. Each refusal is paired with the same request logged in, so a network
# failure cannot pass for a refusal; prints `done` alone
REDPANDA_NO_LOGIN = """
import base64, os, urllib.error, urllib.request
from confluent_kafka import KafkaException
from confluent_kafka.admin import AdminClient
from ingestion.clickstream import KAFKA_USER, kafka_auth

password = os.environ["REDPANDA_PASSWORD"]

def topics(auth):
    AdminClient({"bootstrap.servers": os.environ["KAFKA_BROKERS"], **auth}).list_topics(timeout=10)

topics(kafka_auth(password))
for label, auth in (("no", {}), ("a wrong", kafka_auth("wrong"))):
    try:
        topics(auth)
    except KafkaException:
        pass
    else:
        raise SystemExit(f"Kafka API answered a request with {label} login")

def status(secret):
    basic = base64.b64encode(f"{KAFKA_USER}:{secret}".encode()).decode()
    headers = {"Authorization": f"Basic {basic}"} if secret else {}
    req = urllib.request.Request("http://redpanda:9644/v1/security/users", headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code

got = (status(password), status(None), status("wrong"))
assert got[0] == 200 and set(got[1:]) <= {401, 403}, f"admin API, (logged in, no login, wrong password): {got}"
print("done")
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

    def seaweedfs_auth(self) -> None:
        """Filer and volume HTTP need a JWT; the master's admin routes refuse every other pod (ADR-0013)."""
        got = self.sh("core", "deploy/seaweedfs-all-in-one", SEAWEEDFS_NO_JWT).strip()
        if got != "done":
            self.fail(f"SeaweedFS without a JWT: {got}")
        self.ok("SeaweedFS filer and volume server refuse reads and writes without a JWT")
        got = self.run_as("core", "polaris-catalog-init", "deploy/seaweedfs-all-in-one", SEAWEEDFS_NOT_LISTED).strip()
        if got != "done":
            self.fail(f"SeaweedFS master, from a pod like polaris-catalog-init: {got}")
        self.ok("SeaweedFS master refuses the admin routes to a listed caller")

    def dagster_login(self) -> None:
        """The webserver's login proxy refuses a listed caller without the password (ADR-0013). `make forward` and the
        other smoke checks cover the clients that pass."""
        if "etl" not in self.profiles:
            return
        args = ("governance", "openmetadata-ingestion", "deploy/audit-writer", DAGSTER_NO_LOGIN)
        got = self.run_as(*args).strip()
        if got != "done":
            self.fail(f"Dagster webserver, from a pod like openmetadata-ingestion: {got}")
        self.ok("Dagster webserver refuses a listed caller without the password or with a wrong one")

    def redpanda_login(self) -> None:
        """Redpanda refuses a listed caller without the account on the Kafka and the admin API (ADR-0013). The etl
        checks produce and consume with it."""
        if "etl" not in self.profiles:
            return
        got = self.sh("etl", "deploy/dagster-daemon", REDPANDA_NO_LOGIN, python=True).strip()
        if got != "done":
            self.fail(f"Redpanda, from dagster-daemon: {got}")
        self.ok("Redpanda refuses a listed caller without a login or with a wrong one (Kafka and admin API)")

    def run_as(self, profile: str, workload: str, image_of: str, script: str) -> str:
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
                        "command": ["sh", "-c", script],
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
