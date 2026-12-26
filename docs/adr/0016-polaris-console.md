# ADR-0016: Polaris Console with Keycloak sign-in

- Status: accepted (2026-12-26, #437: option c)
- Date: 2026-12-26
- Issue: #432

## Context
Polaris 1.9.1 has no web UI. The Apache Polaris Console (`apache/polaris-tools`, `console/`) is a separate single-page app
with no release, image or lockfile. The executive chose to adopt it with Keycloak (OIDC) sign-in (#437), which changes
how Polaris authenticates.

## Decision
- **Image:** `lakehouse/polaris-console`, built from one upstream commit (checksum pinned) with our lockfile, served by
  nginx-unprivileged in `core`, on loopback port 8183. Request and limit 64 MiB; no quota change.
- **Same origin:** the console's nginx proxies `/api/` to Polaris, so Polaris needs no CORS. It answers 404 for every path with
  an `oauth` segment, so no token is issued through it, and a patch removes the client ID and secret form from the login page.
- **Polaris authentication `mixed`:** its own tokens (pipelines, Trino, jobs) keep working; it also accepts Keycloak's.
  A Keycloak token is accepted only with the audience `polaris`, which only the public client `polaris-console`
  (authorization code with PKCE) adds. Access tokens live 30 minutes and are held in memory only.
- **Sign-in and logout (amendment, 2026-12-26, #449, ADR-0017):** the patch drops `prompt=login`, so the Keycloak session
  signs in without a password, and the login page starts that sign-in by itself unless a sign-in just failed (the error
  is shown instead, so it does not loop). A page reload therefore signs in again. Logout goes to the sign-out page
  (`VITE_SIGNOUT_URL` in `config.js`, a setting the patch adds).
- **Who is who:** the Keycloak user name must be a Polaris principal. Its active roles are those that the realm roles
  `polaris-<role>` name **and** that Polaris has granted to the principal.

| Persona | Polaris principal | Principal role | In the console |
|---|---|---|---|
| `data_engineer` | `data_engineer` (new) | `service_admin` | everything `root` can: catalogs, principals, roles, grants, data |
| `data_scientist` | `data_scientist` | `data_scientist_role` | `gold` namespace, read only |
| others | none | none | refused (401) |

`service_admin` is the only role that can list catalogs and principals, so anything less leaves the console empty.

## Consequences
- The password of `data_engineer` now administers Polaris, including resetting the credentials that `.env` holds (the
  next `make up` sets the pipeline and `data_scientist` pairs again; `root` cannot be repaired that way).
- `data_engineer` can also create principals with their own credentials, which keep working after that password changes;
  delete them in Polaris.
- Polaris reads Keycloak's signing keys over the Service; Keycloak is in every profile set (ADR-0002, #345). Polaris
  starts without it and accepts only its own tokens until Keycloak answers.
- Removing a role or logging out in Keycloak takes effect when the access token expires.
- On a fresh install, with both one-shot Jobs running, `core`'s limits fill the 6.875 GiB quota exactly: the next pod in
  `core` needs a quota change.
