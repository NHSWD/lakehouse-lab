# Runbook: the stack on Kubernetes

The six profiles, and cert-manager, as Helm releases on a one-node minikube cluster.
Design: `docs/adr/0010-m6-kubernetes-architecture.md`; plans: `docs/milestones/M6.md` and `M7.md`.

## Prerequisites
- Docker Desktop VM of 22 GiB (ADR-0010 s7; `[k8s] vm_gib` in `deploy/budgets.toml`), 20 GB free on its disk, 8 CPUs.
- `minikube`, `kubectl`, `helm`, `kustomize`, `uv`; free host ports of `deploy/ports.toml`.
- Ollama on the host with the two models of `deploy/settings.toml` (profile `ai`).

## Run
```sh
make stack-lock                                  # only if agents or other worktrees share this machine
make doctor
make deps                                    # once, see below: the pinned upstream chart archives
make up PROFILES=etl,governance,bi,ai,obs    # core and governance are always included; writes .env on a first install
make smoke PROFILES=etl,governance,bi,ai,obs     # opens its own port-forwards: stop make forward first
make forward PROFILES=etl,governance,bi,ai,obs   # foreground, in its own terminal
make down                                    # uninstalls the releases, keeps the data volumes and the cluster
make stack-unlock
```
On a cluster that already has an install, `make up` does not create a missing env file: it stops and names the path it
looked for. Another checkout or worktree has its own default `.env`, so point it at the one that installed the cluster:
`make up LAKEHOUSE_ENV_FILE=<that checkout>/.env`.

## Configuration

| Where | Holds |
|---|---|
| Flipt | the value in force of every setting, flag, budget and port (see "Feature flags") |
| `deploy/ports.toml`, `deploy/settings.toml`, `deploy/budgets.toml` | declarations; they only seed flags Flipt does not have |
| `deploy/secrets.toml` | every secret by name, with its kind and purpose; no values |
| `.env` (git-ignored) | secrets only: the generated ones and your API keys |

A new secret is declared in `deploy/secrets.toml` (and given to a workload in `scripts/kube/scoping.py`).

Nothing but Flipt sets a port, setting or flag: not `.env`, not an exported variable. `make up` refuses any line of
`.env` that is not a secret, before it changes anything, and names it. To move a port, change it in Flipt (the UI or
`make config`), then run `make up` again so the pods and the overview page follow.

**An older `.env`** holds such lines. For each one, first check that the Flipt UI shows the value you want (change it
there if not), then delete the line. On a lab without Flipt the files of `deploy/` are used, so edit the file there
before the first `make up`, or move the port with `make config` after it.

If an older `.env` moved one of the sign-in ports below and Flipt does not hold that value, deleting the line moves the
port back without `make up` noticing: after `make up`, run `python3 governance/apply_realm.py` with `make forward`
running in another terminal.

Keycloak builds its sign-in addresses from `PORT_CHAT`, `PORT_GRAFANA`, `PORT_OAUTH2_PROXY_DAGSTER`,
`PORT_OAUTH2_PROXY_JUPYTER`, `PORT_OPENMETADATA`, `PORT_POLARIS_CONSOLE`, `PORT_PORTAL`, `PORT_SUPERSET` and
`PORT_TRINO_HTTPS`. On an installed stack, after changing one of these also run `python3 governance/apply_realm.py` with
`make forward` running in another terminal, or sign-in fails.

`make config` does both for host ports, on a local page. It needs an installed Flipt. Open the URL it prints (127.0.0.1
only, with a token that is new at each start); Ctrl-C stops it. From a worktree, run
`LAKEHOUSE_ENV_FILE=<installing checkout>/.env make config`.

- **Save** writes to Flipt and never to `.env`; **Reset** puts the file's port into Flipt. A port is refused if it is
  outside 1024-65535, reserved (80, 443, 5000, 7000), the port of another entry or in use. A port that `make forward`
  holds does not block keeping that service on it; to give it to another service, stop `make forward` first. The Ollama
  port is only shown.
- **Apply** takes the stack lock, runs `make up` for the installed profiles and applies the Keycloak realm, forwarding
  Keycloak's port for that if nothing does. The page shows the outcome; the output of the commands is in the terminal.
  Restart `make forward` afterwards, and reopen the overview page on its new port if you moved it.

No TLS files travel between checkouts: the cluster issues and keeps them (see "cert-manager and the lab CA").

Run `make deps` once per checkout or worktree, and again when a pinned chart version in `deploy/k8s/*/Chart.yaml` changes: `make up` does not
fetch upstream charts. Changes to the own library chart `deploy/k8s/lib` need no `make deps` for the cluster, because
`make up` and `make metadata-ingest` package it again. The chart render tests of `make check` do not: they use the
packaged copy, so run `make deps` before them after such a change.

With `make forward` running, **http://localhost:8070** is the overview page (pod `portal` in `core`): every UI with its link,
sign-in hint and deep links. `/` searches the UIs, endpoints (copies the address), documents and demo commands. Endpoints
are not status-checked. The page needs a Keycloak sign-in, any persona: an `oauth2-proxy` sidecar holds the pod's port
and nginx listens on loopback only, so without a session no file is served except the sign-out page and what it needs
(ADR-0017). It shows a persona only the UIs, deep links and endpoints it can get into, and the UIs without a sign-in to
`data_engineer` only (hidden from the page, still open on this machine). Your browser checks each UI every 10 seconds: "Reachable" means that something answers on the port, not that it is healthy, and Trino shows as not reachable
until the browser trusts the lab CA (below). Its files are `deploy/config/portal/`; rerun `make up` after changing them.

`core` and `governance` are part of every profile set (#345): Trino, Superset and Grafana log in through Keycloak.
With `bi`, the verify scripts run against the forwarded ports: `uv run python -m tests.e2e.verify_m4` (and `verify_m5`,
`verify_m6`).

## One sign-out for every UI
The overview page shows who is signed in to Keycloak and links to **http://localhost:8070/signout.html** ("Sign out
everywhere"). That page ends the Keycloak session, then calls the logout URL of Superset, Grafana, Dagster, JupyterLab,
OpenMetadata, the chat and the overview page, and lists which of them answered. Signing out on the Keycloak account page also reaches these apps
(front-channel logout, ADR-0017).

After one Keycloak sign-in every UI opens signed in (JupyterLab still asks for its token and Trino asks once per browser).
"Log out" in Superset, Grafana, OpenMetadata, the chat, the Polaris Console or JupyterLab goes to
the sign-out page, so it signs out everywhere; Dagster has no logout of its own. "Logout" in the Trino UI ends the
Keycloak session. A sign-in that failed is shown, not retried; Grafana's local `admin` signs in at
`/login?disableAutoLogin`. Not covered by the sign-out page:
- Trino stays signed in until its token expires: use its own logout.
- A tab that is already open keeps what it shows until you reload it.

A Keycloak session, idle or not, ends 10 hours after sign-in, like the proxy sessions.

On a stack installed before #447 the running realm lacks the clients `portal` and `oauth2-proxy-portal`, the logout URLs
and the session settings. Run `make up` with the env file that installed the stack: it appends
`KEYCLOAK_CLIENT_PORTAL_PROXY_SECRET` and `OAUTH2_PROXY_PORTAL_COOKIE_SECRET` with new random values and leaves every
value the file has. Then run `python3 governance/apply_realm.py` once with `make forward` running in another terminal;
until then the sign-in of the overview page and `make smoke` fail. The note on the audit writer under "OpenMetadata
sign-in" applies.

On a stack installed before #449, also run `python3 governance/apply_realm.py` once after `make up`: Trino's logout
needs the return URL on its realm client.

Port 8585 is a proxy in the portal pod (ADR-0017, #450): after OpenMetadata's own logout it sends the automatic sign-in
to the sign-out page, and it adds `/_signout`. A `make forward` started before this change still goes to OpenMetadata
directly, so restart it. On a stack installed before #450, also run `python3 governance/apply_realm.py` once after
`make up`: the front-channel logout URL is new on the `openmetadata` client.

## Polaris Console
http://localhost:8183 (with `make forward`) is the web UI of the catalog (pod `polaris-console` in `core`, ADR-0016). It signs
in with Keycloak by itself: `data_engineer` administers the whole catalog (`service_admin`), `data_scientist` reads `gold`,
the other personas are refused. There is no client ID and secret sign-in. Its token lives 30 minutes; reload the page for a new one.

On a stack installed before #432 the running realm lacks the client `polaris-console` and its two roles. After `make up`,
run `python3 governance/apply_realm.py` once with `make forward` running in another terminal; until then the sign-in and
`make smoke` fail. The note on the audit writer under "OpenMetadata sign-in" applies.

## Feature flags (Flipt)
http://localhost:8060 (with `make forward`) is Flipt, the feature-flag service (pod `flipt` in `core`, ADR-0018). Only
`data_engineer` gets in, with the Keycloak sign-in of the other UIs; `make config` links to it. It holds every setting and
flag of `deploy/settings.toml`, every port of `deploy/ports.toml` and every value of `deploy/budgets.toml`, grouped in
namespaces (the switcher at the top left; `default` is empty). The groups are `deploy/config/flipt/groups.toml`: a new
setting needs a place there.

**Changing a value there can break the running stack.** `AI_LLM_PROVIDER` and `LANGSMITH_TRACING` (group `ai`) apply with
the next chat question and `RUNTIME__DLTHUB_TELEMETRY` (group `pipelines`) with the next pipeline run. Everything else
applies on the next `make up`, which prints each value where Flipt differs from the files. The files only seed flags
that do not exist, so after editing a file, change the flag in the UI too (or delete it there and rerun `make up`). A
free-form value is a variant flag with one variant; add another in the UI to change it. Container ports are fixed by the
charts: `make up` refuses another value. A host port that moved needs `make forward` restarted.

**Flipt is the only source.** If it is installed and cannot be read, `make up`, the host scripts, the chat, the pipelines
and the evals fail with an error; nothing is sent anywhere and nothing is changed. There is no switch to ignore it.

**Repairing a bad value.** `make up` refuses it and names the group and flag; change it in the UI. `make up` refuses a
memory value of `core` below the file's, so Flipt can always start. It also refuses a flag that gives no value (a
disabled one that is no on/off flag, or one without a default variant): enable it and pick a default variant. If the
sign-in of the UI is broken (for example after a port moved), write the value through Flipt's API, which also enables a
disabled flag and only needs the token in `.env`. With the group, flag and value of your case:
```sh
uv run python - <<'PY'
from scripts.kube.config import labconfig, labflipt

root = labconfig.ROOT
token = labconfig.env_secrets(root, labconfig.env_path(root))["FLIPT_API_TOKEN"]
with labflipt.connect(labflipt.running_port()) as base:
    labflipt.set_value(labflipt.http_request(base, token), "host-ports", "PORT_FLIPT", "8060")
PY
```
Then run `make up` again. If the Flipt pod itself does not start, run `make down` and `make up`: the volume with the flags
is kept, the files install Flipt, and `make up` then applies what Flipt holds.
To evaluate a flag, a reader names its namespace (`X-Flipt-Namespace` header for OFREP).

Its card on the overview page carries a flag: ![the overview page with the Flipt card](../walkthrough/portal-flipt.png)

Evaluation (`/ofrep`, `/evaluate`) needs no credential, from inside the cluster (from the host only the proxy answers); everything else needs `FLIPT_API_TOKEN`, which the proxy adds for
a signed-in browser. After changing that token run `make up` again. `make down` keeps the volume with the flags, `make reset`
deletes it. Flipt's history (a git repository on the volume) records what changed and when, not who.

On a stack installed before #464 the running realm lacks the client `oauth2-proxy-flipt`. After `make up`, run
`python3 governance/apply_realm.py` once with `make forward` running in another terminal.

![Flipt's namespace switcher, listing the groups](../walkthrough/flipt-groups.png)

## cert-manager and the lab CA
Every `make up` installs cert-manager into `lakehouse-cert-manager` before `core` and applies the CA of
`deploy/k8s/cert-manager/ca.yaml` (ADR-0015). From that CA it issues one service certificate, Trino's
(`deploy/k8s/cert-manager/trino.yaml`, Secret `trino-cert`, 90 days, renewed 30 days before). Trino rereads it within
about a minute of a renewal, without a restart.

Clients get only the CA certificate: in the cluster as Secret `trino-ca`, on the host as the git-ignored
`deploy/config/tls/ca.pem`, which `make up`, `make forward` and `make smoke` overwrite. Any checkout can run them.

The CA key exists only in the Secret `lakehouse-ca`, which `make up` and `make down` keep; only `make reset` or
`minikube delete` removes it, and the next cluster gets a new CA. Check it with:
```sh
kubectl --context minikube get clusterissuer lakehouse-ca
kubectl --context minikube -n lakehouse-cert-manager get secret lakehouse-ca -o 'jsonpath={.data.tls\.crt}' \
  | base64 -d | openssl x509 -noout -fingerprint -sha256
```
### Trust the CA in a browser
Without this, a browser warns on Trino's web UI (https://localhost:8443/ui/, with `make forward` running). On macOS:
```sh
make trust-ca    # adds deploy/config/tls/ca.pem to your login keychain, for TLS only; macOS may ask for your password
```
Nothing runs it for you. The CA's name constraints limit what its key could sign to `localhost`, `127.0.0.1` and Trino's
in-cluster names. A new cluster has a new CA: remove the old one, then run it again. To remove every lab CA:
```sh
security find-certificate -a -c lakehouse-ca -Z ~/Library/Keychains/login.keychain-db | awk '/SHA-1/ {print $NF}' \
  | while read -r sha; do security delete-certificate -Z "$sha" -t ~/Library/Keychains/login.keychain-db; done
```

`make down` removes the release and keeps the CRDs, the CA objects, Trino's Certificate and the Secrets.

The first `make up` after the move to cert-manager changes Trino's CA and deletes the old Secret `trino-tls`. Pass every
installed profile, so that all clients get the new CA and are restarted. A checkout may still hold
`deploy/config/trino/tls/` from before: nothing reads it, and it contains a private key, so delete it.

To renew Trino's certificate now (the CA stays), ask cert-manager as `cmctl renew trino -n lakehouse-core` does:
```sh
kubectl --context minikube -n lakehouse-core patch certificate trino --subresource=status --type=merge -p \
  '{"status":{"conditions":[{"type":"Issuing","status":"True","reason":"ManuallyTriggered","message":"manual","lastTransitionTime":"'"$(date -u +%FT%TZ)"'"}]}}'
```

## Kubernetes version
`KUBERNETES_VERSION` in `scripts/kube/common.py` (v1.37.0, ADR-0012). A new cluster gets it. An existing cluster is upgraded
in place, keeping its data, encryption key and kubelet settings, when `make up` starts it. Do not run `minikube start` with
a newer version by hand: minikube then resets the cluster and all Kubernetes objects are lost (ADR-0012). A running cluster
is not touched, so stop it first:
```sh
minikube stop                                # make forward gives up about 2 minutes later
make up PROFILES=etl,governance,bi,ai,obs    # the profiles you had installed
minikube profile list                        # VERSION shows the new one
```
Before the new version starts, `make up` copies the etcd data inside the node to `/var/lib/minikube/etcd.pre-<new>-<time>`
and, afterwards, checks that the namespaces are the same. If it refuses with `lost these namespaces`, minikube reset the
cluster: do not run `make reset` (the volumes are still there). Restore the copy it names:
```sh
minikube ssh                                   # the rest runs inside the node
sudo mkdir /root/manifests
sudo mv /etc/kubernetes/manifests/*.yaml /root/manifests/
while pgrep -x etcd; do sleep 1; done
sudo mv /var/lib/minikube/etcd /var/lib/minikube/etcd.lost
sudo cp -a /var/lib/minikube/etcd.pre-<new>-<time> /var/lib/minikube/etcd
sudo sh -c 'mv /root/manifests/*.yaml /etc/kubernetes/manifests/'
exit
make up PROFILES=etl,governance,bi,ai,obs      # checks the namespaces again
```
The copies stay until you delete them.
minikube cannot downgrade: going back means `make reset CONFIRM=yes` (destroys all data).

## Image pulls and step times
`make up` prints `step <name>: <seconds>s` for the start, the image builds and loads, each release, the final wait and the
total. A new cluster pulls up to 4 images at a time (a kubelet drop-in that `minikube start` reads, see
`scripts/kube/kubelet.py`). A cluster created before that keeps pulling one at a time until it is recreated.

## Encryption of Secrets
Creating the cluster writes the etcd encryption key to `~/.minikube/files/var/lib/minikube/certs/lakehouse-encryption.yaml`
(under `MINIKUBE_HOME` if set), the only host copy. It survives `make down` and `minikube stop`; `make reset` removes it,
`minikube delete` alone does not, and the next new cluster then reuses the key. minikube copies that tree into every profile on the machine. `make smoke` checks that
the stored Secrets are ciphertext.

## Which workload holds which secret
Each workload reads its own Secret `lakehouse-<workload>`; the key lists are in `scripts/kube/scoping.py`. A workload that
needs a new value from `.env` gets it there. Only Trino holds its TLS key (Secret `trino-cert`, core); clients
get the CA certificate (`ca.pem`, Secret `trino-ca`), on the host too.

A setup from before this split is moved by the next `make up`, which deletes the old shared Secrets.

## Connections between pods
Ingress is denied by default; `scripts/kube/network.py` lists who may call whom (ADR-0010, #328). A blocked connection
times out, it is not refused. Add a row there and rerun `make up`. See the rules of a namespace with
`kubectl --context minikube -n lakehouse-core describe networkpolicy`.

`make up` refreshes the policies of every lab namespace, also of profiles not in `PROFILES`, and deletes stale ones,
except in a namespace whose release this run did not upgrade: an `up` with that profile deletes those.
`make down` removes them. Only policies labelled `lakehouse/network-policy=true` are deleted, so one you add yourself
stays.

One limit: refreshing a policy replaces its list of allowed callers. If a calling workload is renamed and its profile is
not upgraded, its old pods are refused until an `up` with that profile.

JupyterLab cannot reach `shop-api` or `redpanda`, although the shared settings name both (`SHOP_API_URL`,
`KAFKA_BROKERS`): no notebook uses them (least privilege). A call from a notebook times out.

## Pod security

Every container runs as a non-root UID with all capabilities dropped, no privilege escalation and the `RuntimeDefault`
seccomp profile, with no exceptions. The namespaces enforce Pod Security `baseline` and warn about and audit
`restricted`.

An install from before this rule has a SeaweedFS volume written by root, which SeaweedFS (UID 1000) cannot take over:
minikube's hostPath volumes ignore `fsGroup`. Volumes are disposable at this stage, so recreate the stack with
`make reset CONFIRM=yes` (deletes the cluster, the data volumes and `.env`).

Only Prometheus and cert-manager mount a ServiceAccount token. A new workload sets `podSecurityContext.runAsUser` to its image's UID.
`make deps` removes the `helm test` hooks from the fetched charts (two run an unpinned `busybox`); run it again on an
existing checkout. `tests/unit/test_k8s_security.py` checks all this and lists the exceptions.

Prometheus verifies the kubelet with the certificate `make up` copies from the node. If the `kubelet-cadvisor` target is
down with a certificate error, the kubelet has a new one: run `make up` again.

## M7 demo
```sh
make reset CONFIRM=yes    # clean state: deletes the cluster, the data volumes and .env
make demo-m7              # ORDERS=1000 changes the scale (default 10000); needs the stack lock and Ollama
```
In order:
1. `make up` with all six profiles, `make smoke`, port-forwards, the pipeline through Dagster.
2. The `verify_m2` checks (reconciliation, dropped file, maintenance), the `verify_m3` gate, the OpenMetadata ingestion checks,
   `verify_m4` (including Grafana and the RAM panels against `kubectl top`), `verify_m5`, the live eval, `verify_m6`, and a
   pod over each namespace quota.
3. The report `build/m7-demo-report.md`, `make down`.

After a failed check, `uv run python -m tests.e2e.demo_m7 --resume` repeats the checks against the existing cluster. It skips
the pipeline, the `verify_m2` checks and the `verify_m3` gate (`--keep` leaves the releases installed, `--skip-eval` leaves out the eval).

## OpenMetadata ingestion: `make metadata-ingest`
Needs `etl` and `governance` installed and a pipeline run (`make demo-m2`). It renders the `openmetadata-ingestion` Job (disabled in the
governance chart, so `make up` never starts it), copies `governance/ingest.py` and the dbt manifest of the Dagster pod into ConfigMaps,
replaces the previous Job, waits for it and prints its log. Superset dashboards are ingested when `bi` is installed. A failed run
keeps its pod: `kubectl -n lakehouse-governance logs job/openmetadata-ingestion`. `make smoke` verifies tags and lineage once it ran.

## OpenMetadata sign-in
Open http://localhost:8585 (with `make forward`); the Keycloak sign-in starts by itself. Use a persona (`KEYCLOAK_PERSONA_PASSWORD_<PERSONA>` in
`.env`). There is no password login and no persona is an OpenMetadata admin (ADR-0006 amendment, #260).

On a stack installed before #260 the running realm lacks the two new clients (`--import-realm` skips an existing realm). After
`make up`, which adds the secrets to `.env`, run this once with `make forward` running in another terminal:
`python3 governance/apply_realm.py`. It applies the realm settings, roles, clients and users of `realm.json`. Until then the sign-in and
`make metadata-ingest` fail.

**Dagster and JupyterLab proxies (#355).** Only `data_engineer` passes them. On a stack installed before #355 the running realm
lacks the role `data_engineer`, so both proxies refuse everyone, and `make smoke` fails, until you run `make up` and then, with
`make forward` running in another terminal, `python3 governance/apply_realm.py`. It keeps the existing
persona accounts, so their Superset, Grafana and OpenMetadata accounts stay as they are. It replaces the clients, so for up
to 5 minutes afterwards the audit writer is refused (HTTP 401) with its old token; wait that long before `make smoke`.

**Dagster login (#348).** Other pods need `DAGSTER_PROXY_PASSWORD` to reach the webserver; `make forward` needs no password
(ADR-0013). `make up` adds the value to an existing `.env`. A 401 in the Dagster proxy at port 8150, in `metadata-ingest` or
in `dagster-exporter` means a pod holds an old value: run `make up` again.

**OpenSearch login (#349).** OpenSearch answers on the Service port only with the user `openmetadata` and
`OPENSEARCH_PASSWORD` (ADR-0013). `make up` adds the value to an existing `.env`; the data volume needs no change. A 401
from OpenSearch in the `openmetadata` log means a pod holds an old value: run `make up` again. For a manual query, run
`curl` inside the `opensearch` container against `127.0.0.1:9201`, which needs no password.

**Redpanda login (#350).** Redpanda asks for the account `kafka` and `REDPANDA_PASSWORD` on the Kafka API and the admin
API (ADR-0013). `make up` adds the value to an existing `.env`, but a topic volume written before the login never gets the
account: the producer and `bronze_clickstream` fail with `ILLEGAL_SASL_STATE` or a similar SASL error, and `make smoke`
fails. Recreate the stack with `make reset CONFIRM=yes` (deletes the cluster, the data volumes and `.env`). For a manual
query, run `rpk` inside the `redpanda` pod, which has the login in its environment.

**Signing key (#303).** The first `make up` with `governance` on a cluster creates the RSA key pair in the Secret
`openmetadata-jwt-keys` and never replaces it. On a stack installed before that, tokens signed with the image's key are refused from
then on; the next `make metadata-ingest` (or `make smoke` after an ingestion) replaces the `ingestion-bot` token. The tokens of
OpenMetadata's other bots are not replaced; the lab does not use them.

**Polaris signing key (#403).** `make up` creates the RSA key pair in the Secret `polaris-token-keys` once per cluster, so
Trino and Spark keep reading the catalog across a Polaris restart. The first `make up` with this change on an installed
cluster replaces tokens signed with the old, temporary key: restart Trino once with
`kubectl --context minikube -n lakehouse-core delete pod -l app.kubernetes.io/name=trino`.

**`invalid_client` in the Polaris log (#403).** `catalog-init` sets the principals' credentials on every `make up`. Polaris
then refuses to exchange (refresh) a token issued before that (`Failed to validate credentials generation`); the client
asks for a new token with its credentials and carries on. No action is needed.

**Old `admin` account (#304).** Every `make up` with `governance` removes admin rights from the OpenMetadata account named `admin`,
which setups from before #260 still have. No manual step is needed.

## Measured results
2026-12-21, M1 Max, 10000 orders, all six profiles, `qwen2.5:7b` on the host. One `make demo-m7` run from a clean state
(commit 6f1408e) passed all 47 checks in about 43 minutes. The Docker VM had the 22 GiB of ADR-0010 s7 (the node shows
21.48 GiB). Requests 13.00 GiB, peaks 13.06 GiB.

**Headroom:** two peaks were above 85% of their limit (the ADR-0010 threshold for amending the numbers): `spark` 2770 of
3072 MiB (90.2%) and `trino` 2844 of 3328 MiB (85.5%). `polaris` was just below it (866 of 1024 MiB, 84.6%).

**Quotas:** in each of the six namespaces the hard limit equalled the profile budget, and a server dry run of a pod 1 MiB over it
was refused (`exceeded quota`).

**Eval:** execution accuracy 85.0% on 40 golden cases (bar 70%); persona and adversarial cases 100% of 9 (bar 100%).

### Requests, limits and peaks
Peaks are `kubectl top` samples over the checks. metrics-server refreshes every 60 s, so a short peak can be missed. Finished
Jobs are not listed.

Node `minikube`: 21.48 GiB memory, `kubectl top node` at the end: 14077Mi used (63%).

| namespace | service | request MiB | limit MiB | peak MiB |
|---|---|---|---|---|
| lakehouse-ai | chat | 448 | 1024 | 232 |
| lakehouse-bi | cube | 640 | 768 | 573 |
| lakehouse-bi | superset | 256 | 1024 | 221 |
| lakehouse-core | polaris | 672 | 1024 | 866 |
| lakehouse-core | postgres | 272 | 512 | 334 |
| lakehouse-core | seaweedfs | 512 | 768 | 570 |
| lakehouse-core | trino | 2928 | 3328 | 2844 |
| lakehouse-etl | dagster-daemon | 1024 | 1536 | 842 |
| lakehouse-etl | dagster-webserver | 208 | 576 | 163 |
| lakehouse-etl | jupyterlab | 96 | 512 | 278 |
| lakehouse-etl | redpanda | 192 | 768 | 268 |
| lakehouse-etl | shop-api | 64 | 128 | 16 |
| lakehouse-etl | spark | 2080 | 3072 | 2770 |
| lakehouse-governance | audit-writer | 64 | 128 | 22 |
| lakehouse-governance | keycloak | 736 | 1024 | 607 |
| lakehouse-governance | oauth2-proxy-dagster | 64 | 64 | 15 |
| lakehouse-governance | oauth2-proxy-jupyter | 64 | 64 | 11 |
| lakehouse-governance | openmetadata-server | 1232 | 1536 | 1127 |
| lakehouse-governance | opensearch | 1216 | 1280 | 1006 |
| lakehouse-obs | dagster-exporter | 64 | 128 | 26 |
| lakehouse-obs | grafana | 192 | 768 | 469 |
| lakehouse-obs | postgres-exporter | 64 | 64 | 13 |
| lakehouse-obs | prometheus | 256 | 512 | 114 |

| profile | requests GiB | quota GiB | limits GiB | quota GiB | peak GiB |
|---|---|---|---|---|---|
| core | 4.28 | 5 | 5.50 | 6.25 | 4.51 |
| etl | 3.58 | 3.75 | 6.44 | 7 | 4.22 |
| governance | 3.30 | 3.5 | 4.00 | 6 | 2.72 |
| bi | 0.88 | 1.25 | 1.75 | 2.5 | 0.78 |
| ai | 0.44 | 0.5 | 1.00 | 2 | 0.23 |
| obs | 0.56 | 0.75 | 1.44 | 1.75 | 0.61 |
| total | 13.00 | | 20.06 | | 13.06 |

### Parity output
Historical (M6): taken while the Compose side of demo-m6 still existed; Compose was removed in M7.

`build/m6-parity.md` of that run. Checksums leave out `_ingested_at` and `_source_file` (the file name holds the dlt load id, a
timestamp).

| section | result | entries |
|---|---|---|
| gold | equal | 7 |
| metrics | equal | 45 |
| access | equal | 10 |
| audit | equal | 9 |

#### gold

| entry | compose | k8s |
|---|---|---|
| daily_revenue | 32 rows, 55IvA0gj/x8= | 32 rows, 55IvA0gj/x8= |
| dim_customer | 2080 rows, gyMDAK2afE0= | 2080 rows, gyMDAK2afE0= |
| dim_date | 32 rows, uWOAIqPdFGQ= | 32 rows, uWOAIqPdFGQ= |
| dim_product | 500 rows, eoMZC/dZzXI= | 500 rows, eoMZC/dZzXI= |
| fct_order_items | 31978 rows, zV0OwlfHKIU= | 31978 rows, zV0OwlfHKIU= |
| fct_page_views | 80050 rows, R/y2tNox6dM= | 80050 rows, R/y2tNox6dM= |
| orders_by_status | 5 rows, M7Js7H+M6fw= | 5 rows, M7Js7H+M6fw= |

#### metrics

| entry | compose | k8s |
|---|---|---|
| analyst fct_order_items.aov | 627.987086 | 627.987086 |
| analyst fct_order_items.orders | 10666 | 10666 |
| analyst fct_order_items.revenue | 5302094.97 | 5302094.97 |
| analyst fct_order_items.units | 50873 | 50873 |
| analyst fct_page_views.page_views | 80050 | 80050 |
| analyst fct_page_views.sessions | 12269 | 12269 |
| analyst funnel.conversion | 0.688157144021517646 | 0.688157144021517646 |
| analyst funnel.conversion_orders | 8443 | 8443 |
| analyst funnel.sessions | 12269 | 12269 |
| business_user fct_order_items.aov | 627.987086 | 627.987086 |
| business_user fct_order_items.orders | 10666 | 10666 |
| business_user fct_order_items.revenue | 5302094.97 | 5302094.97 |
| business_user fct_order_items.units | 50873 | 50873 |
| business_user fct_page_views.page_views | 80050 | 80050 |
| business_user fct_page_views.sessions | 12269 | 12269 |
| business_user funnel.conversion | 0.688157144021517646 | 0.688157144021517646 |
| business_user funnel.conversion_orders | 8443 | 8443 |
| business_user funnel.sessions | 12269 | 12269 |
| data_engineer fct_order_items.aov | 627.987086 | 627.987086 |
| data_engineer fct_order_items.orders | 10666 | 10666 |
| data_engineer fct_order_items.revenue | 5302094.97 | 5302094.97 |
| data_engineer fct_order_items.units | 50873 | 50873 |
| data_engineer fct_page_views.page_views | 80050 | 80050 |
| data_engineer fct_page_views.sessions | 12269 | 12269 |
| data_engineer funnel.conversion | 0.688157144021517646 | 0.688157144021517646 |
| data_engineer funnel.conversion_orders | 8443 | 8443 |
| data_engineer funnel.sessions | 12269 | 12269 |
| data_scientist fct_order_items.aov | 627.987086 | 627.987086 |
| data_scientist fct_order_items.orders | 10666 | 10666 |
| data_scientist fct_order_items.revenue | 5302094.97 | 5302094.97 |
| data_scientist fct_order_items.units | 50873 | 50873 |
| data_scientist fct_page_views.page_views | 80050 | 80050 |
| data_scientist fct_page_views.sessions | 12269 | 12269 |
| data_scientist funnel.conversion | 0.688157144021517646 | 0.688157144021517646 |
| data_scientist funnel.conversion_orders | 8443 | 8443 |
| data_scientist funnel.sessions | 12269 | 12269 |
| regional_analyst fct_order_items.aov | 631.653616 | 631.653616 |
| regional_analyst fct_order_items.orders | 5274 | 5274 |
| regional_analyst fct_order_items.revenue | 2644733.69 | 2644733.69 |
| regional_analyst fct_order_items.units | 25307 | 25307 |
| regional_analyst fct_page_views.page_views | 28636 | 28636 |
| regional_analyst fct_page_views.sessions | 4391 | 4391 |
| regional_analyst funnel.conversion | 0.953541334547938966 | 0.953541334547938966 |
| regional_analyst funnel.conversion_orders | 4187 | 4187 |
| regional_analyst funnel.sessions | 4391 | 4391 |

#### access

| entry | compose | k8s |
|---|---|---|
| analyst dim_customer | 2080 rows, KaAKhgE03s4= | 2080 rows, KaAKhgE03s4= |
| analyst fct_order_items | 31978 rows, zV0OwlfHKIU= | 31978 rows, zV0OwlfHKIU= |
| auditor dim_customer | denied | denied |
| auditor fct_order_items | denied | denied |
| data_engineer dim_customer | 2080 rows, gyMDAK2afE0= | 2080 rows, gyMDAK2afE0= |
| data_engineer fct_order_items | 31978 rows, zV0OwlfHKIU= | 31978 rows, zV0OwlfHKIU= |
| data_scientist dim_customer | 2080 rows, nnroa1bjwGc= | 2080 rows, nnroa1bjwGc= |
| data_scientist fct_order_items | 31978 rows, zV0OwlfHKIU= | 31978 rows, zV0OwlfHKIU= |
| regional_analyst dim_customer | 1049 rows, eSN+yLCzYaY= | 1049 rows, eSN+yLCzYaY= |
| regional_analyst fct_order_items | 15815 rows, GuLq+mG12gA= | 15815 rows, GuLq+mG12gA= |

#### audit

| entry | compose | k8s |
|---|---|---|
| analyst service-account-svc-cube service-account-svc-cube - | yes | yes |
| analyst service-account-svc-cube service-account-svc-cube ai-agent | yes | yes |
| business_user service-account-svc-cube service-account-svc-cube - | yes | yes |
| business_user service-account-svc-cube service-account-svc-cube ai-agent | yes | yes |
| data_engineer service-account-svc-cube service-account-svc-cube - | yes | yes |
| data_scientist service-account-svc-cube service-account-svc-cube - | yes | yes |
| data_scientist service-account-svc-cube service-account-svc-cube ai-agent | yes | yes |
| regional_analyst service-account-svc-cube service-account-svc-cube - | yes | yes |
| regional_analyst service-account-svc-cube service-account-svc-cube ai-agent | yes | yes |

## When it fails
| Symptom | Cause and fix |
|---|---|
| `up` warns `created without encryption at rest`, or `smoke` fails on it | the cluster predates the encryption: `make reset CONFIRM=yes` (destroys data and `.env`) |
| `a minikube cluster exists` | `make reset CONFIRM=yes` (deletes the cluster, the data volumes and `.env`) |
| `error: Metrics API not available` | metrics-server is off: `make up` enables it |
| `bronze = landing` or `every delivery` fails | the volumes hold an earlier run; start from a clean state |
| `password authentication failed` in a bootstrap Job | the Postgres volume keeps an earlier `.env`: `make reset CONFIRM=yes` |
| pods keep old config or an old image after a branch without the Secret `lakehouse-rollout` deployed (it does not update it) | `kubectl --context minikube -n lakehouse-core delete secret lakehouse-rollout`, then `make up` with every installed profile |
| a release stays `pending-install` | `helm` was killed mid-run: `make down` |
| pods `Pending`, "exceeded quota" | the namespace quota of `[k8s.requests]` in `deploy/budgets.toml` |
