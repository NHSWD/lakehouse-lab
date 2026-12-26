# ADR-0017: one sign-out for every UI

- Status: accepted (2026-12-26, approved by the executive in the planning of #447)
- Date: 2026-12-26
- Issue: #447 (PR 1 of 3); #449 (PR 2) and #450 (PR 3) amend it

## Context
Every UI signs in through Keycloak but keeps its own session. Ending the Keycloak session left the apps signed in, and an
app's own logout left the Keycloak session, which signed straight back in.

## Decision
- **Sign-out page** `http://localhost:8070/signout.html`, static files of the portal. With the new public client `portal`
  (authorization code with PKCE) it asks Keycloak with `prompt=none` for an ID token, ends the session with
  `end_session` and `id_token_hint`, then calls each app's logout URL. It never shows or starts a sign-in form.
- **Logout calls do not follow redirects** (`fetch` with `redirect: 'manual'` and `credentials: 'include'`), and come after
  the Keycloak session has ended: a followed redirect of the Jupyter proxy signed straight back in. The browser hides the
  answer (no CORS headers) but takes its cookies, so the page can only say that it sent the call and whether the app answers.
- **Front-channel logout:** the clients of Superset, Grafana, the three proxies and the chat have the same URLs as
  front-channel logout URL, so the account page reaches the apps too. `services.toml` lists them for the page and a unit
  test keeps the two lists equal.
- **Session lifetime:** SSO idle timeout 10 hours, equal to the session maximum and the proxy cookies.
- **The overview page is behind the login wall** (executive, 2026-12-26; server-enforced, not a browser redirect): an
  `oauth2-proxy` sidecar in the portal pod holds the pod's port and nginx listens on loopback only. Any persona gets in
  (no role restriction). Served without a session: `signout.html` and what it needs, among it `signout.json`, a catalogue
  of nothing but Keycloak's address and the logout URLs. The proxy's cookie keeps no token, because the browser sends
  every `localhost` cookie to every UI (#424). Its `/oauth2/sign_out` is one of the logout URLs. 64 MiB (ADR-0002).
- **Who is signed in:** the overview page reads it from its proxy (`/oauth2/userinfo`); it asks Keycloak nothing.
- **The overview page shows a persona only what it can use** (executive, 2026-12-26). This is page filtering only: it
  changes no app's permissions, and `services.json` still holds the whole catalogue. `roles` and `refused` in
  `services.toml` repeat what the apps enforce; a unit test derives them from the apps' config and fails when they drift.
  The page reads the persona's realm roles from `/oauth2/userinfo`. UIs without a sign-in (Spark UI, Prometheus,
  SeaweedFS master and filer, Polaris management) are shown to `data_engineer` only. That hides links: **those ports stay
  open to anyone on this machine.**
- **The plant follows:** a hidden station leaves no trace, and the flows through its place join what is shown on either
  side. "Goods in" (no UI in it) is a closed box for all but `data_engineer`; "Storage and inventory" for who can use no
  UI standing in it (Polaris, SeaweedFS). dlt and Redpanda are shown to `data_engineer` only.
- **Each UI's own sign-in and logout** (amendment, 2026-12-26, #449, PR 2 of 3):
  - Sign-in without a click: Superset (`/login/`), Grafana (`auto_login`), the chat and the Polaris Console. Each shows a
    failed sign-in instead of starting over (ADR-0007 s5, ADR-0008 s6, ADR-0016). Dagster and JupyterLab already went
    straight to Keycloak through their proxies; JupyterLab still asks for its token.
  - The logout of Superset, Grafana, the chat, the Polaris Console and JupyterLab goes to the sign-out page. JupyterLab
    needs its own logout handler (`deploy/images/jupyter/jupyter_server_config.py`), which also drops its token cookie.
    Dagster has no logout: use the overview page's button.
  - Trino has `end-session-url`: its logout ends the Keycloak session, whose front-channel logout reaches the apps. The
    realm allows the return to `/ui/logout/logout.html`.
- **OpenMetadata** (amendment, 2026-12-26, #450, PR 3 of 3). Its logout ends only its own session, takes only `POST` and
  has no redirect setting, so with automatic sign-in it would sign straight back in. A second server in the portal's
  nginx (no new pod) takes its host port; callers in the cluster still use the Service.
  - The UI signs in by itself (`AUTHENTICATION_ENABLE_AUTO_REDIRECT`); a refused sign-in is shown, not started again.
  - `POST /api/v1/auth/logout` passes through and sets a marker cookie for 60 s. `GET /api/v1/auth/login` with the
    marker clears it and redirects to `signout.html`, so the UI's own logout signs out everywhere.
  - `/_signout`, the logout URL of the sweep and of the front-channel logout, sends that `POST` without the marker and
    answers `Clear-Site-Data: "storage"`, which drops the token the UI keeps in the browser. Never `"cookies"`: that
    would clear every app on localhost.
  - The NetworkPolicy of OpenMetadata admits the portal pod. Nothing calls the new port from inside the cluster.
- The portal's files are sent with `frame-ancestors 'none'`. nginx has no backend and no secret; the sidecar has the
  client secret and the cookie secret of `oauth2-proxy-portal`.

## Consequences
- Not covered by the sign-out page: Trino (an `https` cookie that an `http` page cannot clear) until its token expires;
  tabs already open until they are reloaded.
- Like the other proxies, the overview page's proxy does not ask Keycloak again for 10 hours: a Keycloak session ended in
  another way than a logout leaves the page open until then.
- The request with which `signout.html` checks the client logs a `CODE_TO_TOKEN_ERROR` warning in Keycloak; that type is not stored.
- Any page can send the browser to `signout.html` or to OpenMetadata's `/_signout` and so sign the user out. Accepted
  for a lab on localhost.
- OpenMetadata is reached from the host only through the portal pod: with the portal down, port 8585 is down.
- A running realm is not re-imported: `governance/apply_realm.py` now also applies the realm-level settings. An existing
  env file gets the two new secrets from `make up`; the others are kept.
