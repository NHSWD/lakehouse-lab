# ADR-0017: one sign-out for every UI

- Status: accepted (2026-12-26, approved by the executive in the planning of #447)
- Date: 2026-12-26
- Issue: #447 (PR 1 of 3; each UI's own sign-in and logout, then OpenMetadata, follow)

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
- **Front-channel logout:** the clients of Superset, Grafana, both proxies and the chat have the same URLs as
  front-channel logout URL, so the account page reaches the apps too. `services.toml` lists them for the page and a unit
  test keeps the two lists equal.
- **Session lifetime:** SSO idle timeout 10 hours, equal to the session maximum and the proxy cookies.
- **Who is signed in:** the overview page asks the same way, by a redirect to Keycloak and back on every load. It does so
  only after a request showed that Keycloak answers and knows the client, so it cannot strand the user on an error page.
- The portal sends `frame-ancestors 'none'`. It stays without a backend or a secret; it keeps no token.

## Consequences
- Not covered: Trino (an `https` cookie that an `http` page cannot clear) until its token expires; OpenMetadata until PR 3;
  tabs already open until they are reloaded.
- A load of the overview page with a session is a Keycloak `LOGIN` of the client `portal`, which reaches the audit log.
  The request that checks the client logs a `CODE_TO_TOKEN_ERROR` warning in Keycloak; that type is not stored.
- Any page can send the browser to `signout.html` and so sign the user out. Accepted for a lab on localhost.
- A running realm is not re-imported: `governance/apply_realm.py` now also applies the realm-level settings.
