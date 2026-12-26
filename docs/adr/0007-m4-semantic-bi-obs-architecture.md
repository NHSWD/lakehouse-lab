# ADR-0007: M4 semantic layer, BI and observability architecture

- Status: accepted
- Tag: **team** (tool choices inside the approved M4 plan, #175; flagged in the next brief). The 24 GiB cap in ADR-0002 is tagged
  **executive** (decision 1 of the plan).
- Date: 2026-12-16
- Deciders: Staff Engineer
- Inputs: `docs/milestones/M4.md`, `docs/research/0005-m4-semantic-bi-obs.md` (measurements, pins, unknowns), ADR-0002, ADR-0006

## Context
M4 adds a semantic layer, Superset and Prometheus/Grafana to the M3 stack. This ADR fixes the contracts that P5, G4, AI1, D12 and
Q4 build against. Marks **[V]**, **[I]** and **[U]** carry over from research note 0005. Every [U] has an owner and a fallback in s9.

## Decision

### 1. Semantic layer: Cube
Cube `cubejs/cube:v1.8.42` (pin the index digest from the note), Postgres-wire SQL API for Superset, REST for M5, Trino driver.
`CUBEJS_CACHE_AND_QUEUE_DRIVER=memory`, no Cube Store, no pre-aggregations. MetricFlow is rejected: it has no OSS serving API, so it
would need a custom service and could not feed Superset [V].
- The SQL API (container port 15432) is **not published**; the REST API is published on host port **8100** (`cube-api`, container 4000).
- Cube has no `/metrics` [V]; it is watched through cAdvisor and `/readyz`.
- **Naming convention:** cube names equal gold table names (`fct_order_items`, `dim_customer`, ...). OpenMetadata's lineage from
  Superset datasets to gold depends on it [I].
- Models, metrics, owners and tests live in `semantic/` (AI1).

### 2. Persona propagation: path (a)
Superset connects to the Cube SQL API (`cube_sql` database) with "Impersonate the logged in user". Cube's `checkSqlAuth` accepts
only known personas, and its `driverFactory` opens the Trino connection as `svc-cube` (Bearer) with user = persona, so Trino applies
masks, row filters and `impersonation` rules [V]. Audit rows show `session.user` = persona and `principal` = `svc-cube`.
- Superset needs no code for this [V]. Path (b), Superset to Trino with a connection mutator and a refreshing service token, is
  **dropped in M4**. The milestone's (b) ("generated views") does not exist [V]. So **`svc-superset` is not created**; SQL Lab for
  `data_engineer` runs on `cube_sql`. If direct Trino SQL Lab is wanted later, an ADR adds the mutator and the account.
- The SQL-API password is a shared secret that lets its holder claim any persona. Mitigation: the port is `expose`d only, the secret
  is generated in `scripts/gen_env.py`, and `checkSqlAuth` rejects names outside the persona list.
- `svc-cube` has no grants of its own and may only impersonate personas (`impersonation` rule). The `rules.json` fallback
  (generated Cube access policies) is not needed.

### 3. Row filters on facts (resolves the left-join leak)
A Trino row filter on `dim_customer` does not limit facts, so `regional_analyst` saw the hidden customers' revenue under a NULL
country through Cube's left join [V]. Joining with `inner` is not enough: a query that never touches `dim_customer` (revenue by
product) would still return other countries' totals.
**Decision:** filter the fact itself. dbt adds a non-PII `customer_country` column to `fct_order_items` (gold already inner-joins
customers, so every row has one) and to `fct_page_views` where a customer is known; `rules.json` gets a `regional_analyst` filter
on those tables. The country list is defined once in dbt; a unit test keeps the `dim_customer` address filter and the new column
filter in sync. Cube joins stay as modelled. The parity tests (AC 1) include `regional_analyst`.
Owners: dbt column by data-engineer (new issue, before AI1's parity tests), rules by G4.

### 4. Trino access
Clients of Trino (`svc-cube`, `svc-prom`, the exporter) use the **HTTPS** listener (`CPORT_TRINO_HTTPS`), verified against the
repo CA. With authentication on, the plain-HTTP listener **did not enforce tokens or impersonation** in the spike (a bad token and
no token were accepted) [V]. So the HTTP port stays unpublished to anything but the container health check, and no M4 service
may be configured against it. `svc-prom` gets `system_information: read` (otherwise `/metrics` returns 403 [V]).
The exporter logs in as `svc-exporter` (amended in D12): read-only, `SELECT` on the `$snapshots` and `$files` metadata
tables of bronze, silver and gold, without the `$files` columns holding data values. Trino hides a table from
`information_schema` without a grant on the table itself, so the exporter names its tables in code.
`business_user` is an impersonation target with gold `SELECT`. "Denied a direct Trino query" must therefore be enforced at login:
G4 does this with Trino's OAuth2 user mapping
(`http-server.authentication.oauth2.user-mapping.pattern` in `config.oauth2.properties`), which refuses a login whose principal is
`business_user`. Impersonation by `svc-cube` is unaffected. No Keycloak client role is used.

### 5. Superset
- Custom image `apache/superset:6.1.0` + pinned `psycopg2-binary`, `trino` and `authlib` (not in the base image [V]); metadata DB in
  the core Postgres; init one-shot (`db upgrade`, `init`, dashboard import). One worker, sync SQL Lab, no Redis or Celery.
- Login: FAB `AUTH_OAUTH`, provider `keycloak`, roles from a `groups` claim (Keycloak "User Realm Role" mapper) through
  `AUTH_ROLES_MAPPING` [V]. A persona with no mapped role is **not** refused at login: FAB creates the user with the empty
  `Public` role, so `auditor` logs in and every dashboard call returns 403 (measured by `make demo-m4`; corrected 2026-12-18, #200). Refusing
  the login itself would need a custom security manager and is not planned. The public/back-channel
  hostname split is done as for Trino (G4, [U]).
- OpenMetadata reads Superset through the API connection with a local `svc-om` user (`provider: db` works under OAuth) [V].
- Port: host **8088**.
- **Sign-in and logout (amendment, 2026-12-26, #449, ADR-0017):** `/login/` goes to Keycloak by itself (a `before_request`
  redirect; FAB has no setting for it), except after a failed sign-in, where the same hook shows the error itself (Superset's login page shows no flashed message), so a failing sign-in does not loop.
  `LOGOUT_REDIRECT_URL` is the sign-out page. Grafana does the same with `auto_login` and `signout_redirect_url`.

### 5a. The audit dashboard (amendment, 2026-12-26, #433, #445)
The auditor gets one Superset dashboard over `audit.events`. Cube never runs as `auditor` (s2), so these charts use a second
database, `trino_audit`, that goes to Trino directly. Decisions:
- **The user's own token, no impersonation grant.** The database uses Superset's per-database OAuth2: each user authorizes once
  (a new tab, already signed in at Keycloak) and Superset sends that user's token to Trino. `rules.json` does not change: no
  service account and no new impersonation rule, so Trino alone decides who reads `audit`. A `svc-superset` account allowed to
  act as `auditor` was rejected: it would put a standing credential for the audit log into Superset.
- **Own Keycloak client** `superset-trino` (public, PKCE, audience `trino`), so Superset's login tokens stay useless at Trino.
- **Roles.** Realm role `superset-audit` (only the auditor) maps to the Superset role `Audit`: Gamma without data access, plus
  `trino_audit`. `DASHBOARD_RBAC` limits the dashboard to that role. This replaces s5's "auditor gets `Public`".
- **No Keycloak login is a Superset Admin** (executive, #445). An Admin could repoint `trino_audit` to capture the auditor's
  token or to show invented audit data. `superset-admin` is gone; the only Admin is the local `admin`.
  `data_engineer` holds `superset-alpha` and `superset-sqllab` (SQL Lab).
- **`superset-alpha` maps to `Builder`**, not to the built-in `Alpha`: Alpha reads every database (`all_database_access`,
  `all_datasource_access`), which includes `trino_audit`. `Builder` is Alpha without any data access, plus `cube_sql`. It can
  build datasets, charts and dashboards on business data; it cannot edit connections, users or roles, and is not shown the
  audit dashboard, dataset or database. `svc-om` keeps `Alpha`.
- **Only an Admin writes the audit side.** Superset 6.1 lets Alpha import assets onto any database and put a chart it
  cannot read on a dashboard. A check before every metadata write (`superset_config.py`) refuses a non-Admin who creates or
  changes a dataset or chart on `trino_audit`, or a dashboard that holds such a chart or is shown to `Audit`.
- **The OAuth2 callback must come from the user who started it.** Superset stores the token for the user named in the
  signed `state`, so a link started by one user and opened by the auditor would hand over the auditor's token.
- **Every `superset-init` resets what an earlier Admin left**: other accounts keep only roles a Keycloak login can give
  and leave every user group, the `Public` role is emptied, extra datasets and charts on `trino_audit` are deleted, and its stored tokens are dropped (one click to authorize again).
- **Limits.** Whoever holds `.env` (local `admin` password) or the cluster can still change all of this. A Builder can still
  send the auditor a link to an unsaved view; its query runs as the auditor and the result stays in the auditor's browser.
- **Two workarounds for Superset 6.1** in `superset_config.py`: the lab CA is set on the token session (the Trino client
  ignores `verify` then), and a dead refresh token leads to a new authorization instead of a lasting error.

### 6. Observability
| Target | How |
|---|---|
| containers | cAdvisor `ghcr.io/google/cadvisor:v0.61.1`, flags from note s4 (`--privileged`, `--cgroupns host`, Docker socket read-only, `--docker_only`, `--store_container_labels=false`). Working set equals `docker stats` [V] |
| Trino | `/metrics` over HTTPS with a `svc-prom` token; `metric_relabel_configs` keep-list (5,930 series otherwise) |
| Polaris | `:8182/q/metrics` (internal) |
| SeaweedFS | add `-metricsPort=9327` to the server command |
| Postgres | `postgres_exporter` v0.21.1 |
| Dagster, gold freshness, Iceberg counts | Python exporter in `orchestration/` (D12), with `prometheus_client` and the `trino` client; Dagster has no `/metrics` and `/metrics` returns the SPA with 200, so it is never a health check |
| Cube | none |
- Grafana 13.4.0 with `generic_oauth` to Keycloak, role from the `roles` claim [V]; Prometheus v3.17.0 with 2 days of retention.
- **cAdvisor holds the Docker socket and is effectively root on the VM [I].** It publishes no port, and the `docker stats` fallback
  would need the same mount.
- Prometheus ports 9090 and Grafana 3030 are bound to `127.0.0.1` as in ADR-0002 s5.

### 7. RAM
`bi` stays **3 GiB** and `obs` stays **1.5 GiB**. Measured resident use is about 0.4 and 0.35 GiB, but limits are what count.

| `bi` | MiB | `obs` | MiB |
|---|---|---|---|
| superset | 1024 | prometheus | 512 |
| superset-init (one-shot) | 768 | grafana | 640 |
| cube | 512 | cadvisor | 128 |
| | | postgres-exporter | 64 |
| | | dagster-exporter | 128 |
| **total** | **2.3 GiB** | **total** | **1.47 GiB** |

**Amended 2026-12-18 (#198, from clean-state `make demo-m4` runs of 2026-12-17 and 2026-12-18):** `cube` 512 to **768** (peaks 461, then 575
of 640 with bursts from dashboard loads), `grafana` 640 to **768** (peak 640 at the old limit; 409, 53%, at the new one). So `bi`
limits sum to 2.5 GiB and `obs` to 1.59 GiB. Budgets: `bi` 3 to **2.5**, `obs` 1.5 to **1.75**. `trino` (core, ADR-0002) goes 2560 to
3072: peaks 2388 and 2553 at the old limit, 2617 (85.2%) at the new one; it grows toward its limit and is **kept at 3072**, since
the JVM heap is capped at 1700m and no OOM kill or restart occurred. The five-profile budget is 6 + 7 + 6 + 2.5 + 1.75 =
**23.25 GiB** of the 24 GiB cap (21.25 GiB of limits). The measured peaks are in `docs/runbooks/m4.md`.

`core+etl+governance+bi+obs` = 5.5 + 7 + 6 + 3 + 1.5 = **23 GiB of budget** against the new 24 GiB cap (ADR-0002 amendment).

### 8. Ports (host side; `deploy/ports.toml`)
`cube-api` 8100 (`bi`). Superset 8088, Prometheus 9090 and Grafana 3030 as in ADR-0002. Container-side: `cube-api` 4000, `cube-sql`
15432, `superset` 8088, `prometheus` 9090, `grafana` 3000, `cadvisor` 8080, `postgres-exporter` 9187, `seaweedfs-metrics` 9327,
`dagster-exporter` 9400. None of the container-only ports is published.

### 9. Open unknowns (owner, fallback)
| Unknown | Owner | Fallback |
|---|---|---|
| Real Keycloak tokens (audience, lifetime) for `svc-cube` and `svc-prom` in front of Trino; `driverFactory` refreshes before expiry | G4 | static service JWT signed with the Trino key, as in the spike |
| Keycloak public/internal hostname split for Superset and Grafana | G4 | per-tool `authorize_url` on the public host, metadata on the internal one |
| OpenMetadata Superset ingestion and lineage (not run) | G4 (ingestion, **first thing**), D12 (lineage) | Postgres connection to the Superset DB, no lineage |
| Time-grain, filter and `LIMIT` SQL from Superset on the Cube SQL API | AI1 | virtual datasets with explicit SQL |
| Long-run RAM (Prometheus, Superset, cAdvisor), Superset init peak | Q4 | amend the limits table |
| `business_user` denied direct Trino query (s4) | G4 | resolved: OAuth2 user mapping |

## Alternatives considered
- **MetricFlow**: no OSS server; rejected (s1).
- **Path (b), Trino impersonation from Superset**: needs a mutator and token refresh, and the generated views do not exist.
- **Cube joins as `inner` only, or accepting the NULL row**: leave other countries' totals visible (s3).
- **`docker stats` exporter instead of cAdvisor**: needs the same socket and gives less; kept only as a fallback.

## Consequences
- ADR-0002 is amended: cap 24 GiB, VM at least 26 GiB (executive).
- A new data-engineer issue adds `customer_country` to the gold facts. G4 and AI1 depend on it.
- Plan deviations to flag: `svc-superset` is not created; the "M4" combination in `budgets.toml` becomes the five-profile full set.
- Research note 0005's summary row says both budgets hold "with margin"; this ADR supersedes that wording for `obs`.

## Review
Done for the first run (see the amendment in s7). After Q4's `make demo-m4`: replace the limits above with measured peaks and amend if any exceeds 85% of its limit.
