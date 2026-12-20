"""Checks that hold for every profile: what is reachable from outside and who may read Secrets."""

from __future__ import annotations

import json

from ..common import NS_PREFIX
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


class SecuritySmoke(SmokeBase):
    def items(self, kind: str) -> list[dict]:
        return json.loads(self.c.kubectl("get", kind, "-A", "-o", "json"))["items"]

    def not_published(self) -> None:
        """The Compose checks on published ports: here nothing leaves the cluster except through a port-forward."""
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
