# ADR-0018: Flipt for feature flags

- Status: accepted
- Date: 2026-12-26
- Issue: #462, #464, #466

## Context
Flags are declared in `deploy/settings.toml` (#456) and change only with a new `make up`. The executive wants to change
them from a UI, with a feature-flag product, and have the next chat question or pipeline run follow.

## Decision
- **Flipt v2**, image `docker.flipt.io/flipt/flipt:v2.14.3`, pinned by digest, runs in `core`. One process, no database.
- **Licence:** Fair Core License 1.0 (source-available, not open source); each release becomes MIT after two years
  ([licence](https://github.com/flipt-io/flipt/blob/v2/LICENSE)). We use no paid Pro feature
  ([list](https://docs.flipt.io/v2/licensing)). The start-up warning about a missing licence key is expected.
- **Storage:** the [`local` backend](https://docs.flipt.io/v2/configuration/storage), a git repository on a small persistent volume, with no remote. UI and API changes are
  commits. The image runs as uid 100, gid 1000, so the volume needs `fsGroup: 1000`.
- **Outbound calls off:** `meta.telemetry_enabled: false` and `meta.check_for_updates: false`. Both are on by default
  ([telemetry](https://docs.flipt.io/v2/configuration/telemetry)).
- **Declaration and creation:** `settings.toml` stays the list of flags. `make up` creates each missing one through the
  API: a `false`/`true` flag as a boolean flag, any other as a variant flag with the `allowed` values and the `default`.
  An existing flag answers `409` and is left alone, so a value set in the UI is never overwritten.
- **Access:**
  - Evaluation (`/ofrep`, `/evaluate`) needs no credential. Everything else needs one static token, a new generated
    secret in `deploy/secrets.toml`, held by Flipt, the proxy in front of it and `make up`.
  - The UI is behind `oauth2-proxy` for `data_engineer` only, as for Dagster, with its own Keycloak client secret and
    cookie secret, and it joins the one sign-out (ADR-0017). The proxy layer adds the token, so there is no second
    sign-in.
  - NetworkPolicy admits only that proxy and the services that read flags. A reader can read flags, not change them.
  - With one shared token, history is expected to show what changed and when, but not which person.
- **RAM:** request 64 MiB and limit 128 MiB for Flipt, 64 MiB for the proxy. The `core` quota is full, so it grows from
  6.9375 to 7.125 GiB. The build PR measures the real peak.
- **If Flipt cannot be read**, nothing stands in for it: the reader fails with an error, so nothing leaves the host and
  nothing costs money (amendment #466). API keys are still needed for paid use, which stays a `decision` issue.
- **Readers** use the OpenFeature SDK, so the product can be replaced. Which provider package is settled when the services
  are changed. dlt does not use it: the pipeline reads the flag and sets dlt's setting before each run.

## Alternatives
- **Flipt v1:** [GPL-3.0, with patch releases as needed](https://github.com/flipt-io/flipt/blob/main/README.md). The
  fallback if the v2 licence becomes a problem.
- **Unleash, Flagsmith:** need a PostgreSQL database
  ([Unleash](https://docs.getunleash.io/deploy/getting-started),
  [Flagsmith](https://github.com/Flagsmith/flagsmith/blob/main/docker-compose.yml)), and Unleash's open-source edition has
  [no single sign-on](https://docs.getunleash.io/support/oss-comparison).
- **A flag page in `make config`:** no new service, but it runs only while started on the Mac, and pods could not read it.
- **No sign-in in Flipt, NetworkPolicy alone:** less to build, but any admitted reader could then change the flags.

## Amendment 2026-12-26 (#464): everything in Flipt, in groups
Decided by the executive during the build of #464.

- **Scope:** Flipt holds every entry of `deploy/settings.toml` (`[settings]` and `[flags]`) and every value of
  `deploy/budgets.toml`, not only the three flags. Whoever can open Flipt has to know that changing these can break a
  running lab; the executive accepts that. Every description starts with that warning. Secrets never go into Flipt:
  `make up` reads these two files and `groups.toml`, never `.env`.
- **Types:** a `false`/`true` flag is a boolean flag. A free-form value is a variant flag with one variant, the current
  value, so another can be added in the UI. A list of profiles is one comma-separated string.
- **Existing flags:** `make up` never changes one, so after a file is edited its flag keeps the old value, which
  replaces the file's (see below).
- **Groups:** Flipt v2 namespaces, which the UI offers in its switcher; segments and metadata do not group the flag list.
  `deploy/config/flipt/groups.toml` declares them once; `make up` refuses a name without a group. `default` stays empty.
- **For readers:** a flag is found by namespace and key. Name the namespace with the `X-Flipt-Namespace` header (OFREP)
  or `namespaceKey` (`/evaluate/v1`). A budget's key is its name in the table (`memory-limits`/`core`), a combination's
  its name in lower case with hyphens. Moving a name to another group creates a new flag and leaves the old one.

## Verified and not verified
Checked on 2026-12-26 with a throwaway arm64 container: it runs as uid 100, gid 1000, keeps flags in a git repository,
warns that no licence key is set, boolean and variant flags created through the API, `409` on a
second create, both evaluated through OFREP before and after a restart, about 49 MiB after 300 requests of each of three
kinds, `/health`, and with `authentication.required` and the evaluation exclusions: management refused without the token
(`401`) and allowed with it, evaluation allowed without it.

Still to verify in the build PR:
- The UI opens without its own sign-in when the proxy layer adds the token. Only the API was tried. The layer is
  `oauth2-proxy` header injection (its alpha configuration) or an nginx server like the portal's.
- Flags on the persistent volume survive a pod restart (the restart above reused the container, not a volume).
- Peak memory in the cluster.
- History does not name the person who changed a flag.
- Another website cannot change a flag through a signed-in browser, since the proxy adds the token to any request that
  has its session cookie.

## Consequences
- One more UI, port, secret and volume. `make reset` deletes the volume, and flags return to their defaults.
- `.env` holds secrets only, so there is one place to look for everything else.
- The Flipt pod needs the token in its configuration; a new token means a restart.

## Amendment 2026-12-26 (#466): Flipt is the only source, ports too
Decided by the executive: "no fallbacks, only Flipt" and ".env must go".

- **One source:** every setting, flag, budget, host port and container port is a flag, and `make up`, the host scripts and
  the services read them from Flipt. Neither `.env` nor a shell variable overrides one. There are no built-in safe values
  and no switch to ignore Flipt.
- **Unreadable Flipt:** `make up`, the host scripts, the chat, the pipelines and the evals fail with a clear error.
  Nothing is sent anywhere and nothing is changed.
- **`.env`** holds the secrets of `deploy/secrets.toml` only, until OpenBao replaces it in later changes. Any other line is
  refused before anything changes, whether or not Flipt is installed. `make config` saves to Flipt and needs one.
- **The files of `deploy/`** only seed flags Flipt does not have. They are also read in Flipt's place where there is no
  Flipt at all: a first install (no statefulset yet, or no minikube profile) and runs with no lab (CI, unit tests). That
  decision is in one place, `running_port` and `reading` of `scripts/labflipt.py`. A cluster that does not answer while
  its minikube profile exists counts as unreadable, not as absent. To start a new lab with other ports, edit
  `deploy/ports.toml`, or move them with `make config` after the first `make up`.
- **When it applies:** the three flags the services read with the next chat question or pipeline run, everything else on
  the next `make up`. A value in Flipt masks a later edit of the file; `make up` prints every difference.
- **Checks:** a bad value is refused before anything changes, naming the flag. A host port is checked for range, reserved
  numbers, duplicates and, when it moved, for being free. A moved port, in either direction, updates the realm.
- **A bad value stays repairable without deleting data:** `make up` refuses a memory value of `core` below the file's, so
  Flipt can start, and container ports cannot be changed (the charts and NetworkPolicies hold them literally). The value
  is changed in the UI, or through Flipt's API when the sign-in is broken (`docs/runbooks/k8s.md`, "Feature flags").
- **Readers:** pods use the OpenFeature SDK with its OFREP provider, behind `featureflags/`, and evaluate on each use.
  NetworkPolicy admits `chat` and `dagster-daemon`. The host scripts use a port-forward of their own to the pod, so a
  moved host port does not lock the lab out. dlt's setting is applied by the pipeline before each run.
- **Writers:** `make up` creates missing flags and replaces outdated descriptions, never values. `make config` changes
  host ports.
- **Cost accepted:** while Flipt is down, the chat does not answer and pipelines and host scripts stop.
