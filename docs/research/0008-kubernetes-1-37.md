# 0008 - Kubernetes 1.37 support of what the repo installs

Date: 2026-12-20. Author: platform-engineer. Issue: #289.

## Question
Does everything this repo installs run on Kubernetes 1.37?

## Answer
Yes, as far as the sources and the checks below go. **No upstream chart or application here publishes a tested-on-1.37
statement**, so for those the evidence is their `kubeVersion` constraint, the APIs they render and the live run in the PR.

The repo installs **no CRDs and no operators** (no chart archive has a `crds/` directory; the render has no
`CustomResourceDefinition`). CloudNativePG, listed in research 0007, was not adopted.

## Live checks (throwaway minikube profile, 2026-12-20, arm64)
- New 1.37.0 cluster, all six profiles: `make up` and `make smoke` passed.
- 1.35.1 to 1.37.0 upgrade with `core`, then `make smoke`: passed; the same namespaces and volumes, data intact.

## Checks on the six rendered charts (`--kube-version 1.37.0`)
- APIs: only `v1`, `apps/v1`, `batch/v1`, `policy/v1` and `rbac.authorization.k8s.io/v1`. None is removed in 1.36 or 1.37.
- `kubeconform -strict -kubernetes-version 1.37.0`: 93 resources valid, 0 invalid, 0 skipped.
- No `externalIPs` (deprecated in 1.36) or `gitRepo` volumes.

## Components
| Component | Version | Declared constraint | 1.37 |
|---|---|---|---|
| Helm | 4.3.2 | supports 1.34 to 1.37 [1] | stated |
| minikube | 1.39.0 | 1.28.0 to 1.37.0 [2] | stated |
| metrics-server (addon) | 0.9.0 | 1.34 and later [3] | stated |
| grafana chart | 15.5.0 | `^1.25.0-0` [4] | in range |
| prometheus chart (and subcharts) | 31.3.1 | `>=1.19.0-0`, `>=1.25.0-0` [4] | in range |
| oauth2-proxy chart | 10.7.4 | `>=1.16.0-0` [4] | in range |
| trino, polaris, seaweedfs, keycloakx, opensearch, openmetadata, postgres-exporter charts | `deploy/k8s/*/Chart.yaml` | none [4] | not stated |
| Plain templates (Postgres, Spark, Dagster, Redpanda, JupyterLab, Cube, Superset, chat) | images in `deploy/k8s` | no Kubernetes API use | not stated |

## Upgrade notes that could matter (1.36 is skipped) [5]
- 1.37: SELinux mount default, `scheduling.k8s.io/v1alpha2` removal and removed kubelet cAdvisor flags. None is used here.
- 1.36: renamed metric `volume_operation_total_errors`; no dashboard here uses it.
- kubeadm upgrades one minor at a time [6]. A plain `minikube start` with a newer version made minikube reset the
  cluster, with or without the skip; ADR-0012 has the cause and what `make up` does about it.

## Sources
1. https://helm.sh/docs/topics/version_skew/
2. https://github.com/kubernetes/minikube/blob/v1.39.0/pkg/minikube/constants/constants.go
3. https://github.com/kubernetes-sigs/metrics-server#compatibility-matrix
4. `Chart.yaml` inside the pinned archives that `make deps` fetches (`Chart.lock`)
5. https://github.com/kubernetes/kubernetes/blob/master/CHANGELOG/CHANGELOG-1.37.md and `CHANGELOG-1.36.md`
6. https://kubernetes.io/releases/version-skew-policy/
