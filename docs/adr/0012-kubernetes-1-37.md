# ADR-0012: Kubernetes 1.37.0

- Status: accepted
- Tag: **executive** (#289, 2026-12-20: update Kubernetes)
- Date: 2026-12-20
- Deciders: executive (the update); platform-engineer (version and upgrade path)
- Amends: the k8s version in ADR-0010 s10

## Context
The cluster was pinned to v1.35.1. The installed minikube (v1.39.0) offers v1.28.0 to v1.37.0, with v1.37.0 as its default.
Component support is in `docs/research/0008-kubernetes-1-37.md`.

## Decision
1. Pin v1.37.0 in `scripts/kube/common.py` (`KUBERNETES_VERSION`), the CI schema check and the nightly cluster.
   `tests/unit/test_k8s.py` fails if the three differ. minikube (v1.39.0) and Helm (v4.3.2) stay.
2. An existing cluster is upgraded in place by `make up` after `minikube stop`, from 1.35.1 directly to 1.37.0. It is not
   recreated: its etcd, volumes, encryption key and kubelet settings stay.
3. Before starting the newer version, `make up` starts the old one, removes the four control plane manifests in
   `/etc/kubernetes/manifests`, waits for etcd to exit, copies its data dir inside the node and stops it again.
4. After the new version starts, `make up` compares the namespace UIDs with those of the old cluster, and refuses to go on
   if any is gone (the record stays in the minikube profile until the check passes). minikube exits 0 after a reset, so
   nothing else would notice before the charts were installed into the empty cluster.

Step 3 is needed because a plain `minikube start` with a newer version loses the cluster. The new kubelet first starts the
old etcd static pod, minikube rewrites the manifest under it, and etcd never comes back. After about 4 minutes minikube
prints `Unable to restart control-plane node(s), will reset cluster`, runs `kubeadm reset` and exits successfully, with
**every Kubernetes object gone**. On throwaway clusters this happened for 1.35.1 to 1.37.0 and also for one minor version
(1.35.1 to 1.36.4), so going through 1.36 does not help. With the manifests removed first, the direct upgrade kept
everything (#289).

## Consequences
- An upgrade takes one extra start of the old version.
- Running `minikube start` by hand with a newer `--kubernetes-version` can lose the cluster's objects; use `make up`.
- kubeadm supports one minor version at a time, so 1.35 to 1.37 is outside upstream support. It was tested on a
  single-node cluster with the `core` profile. Upgrades from older versions were not tested.
- minikube cannot downgrade a cluster: going back to 1.35 means recreating it.
- A running cluster keeps its version, because `make up` only starts a stopped one.
