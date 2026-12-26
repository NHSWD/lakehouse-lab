/* The Keycloak session as the overview and sign-out pages see it: the public client `portal`, authorization code with
   PKCE and prompt=none, so these pages never show a sign-in form (ADR-0017). */
(function (root) {
  "use strict";

  const CLIENT = "portal";
  const TIMEOUT_MS = 4000;

  function issuer(data) {
    const keycloak = data.services.find((s) => s.id === "keycloak");
    // the realm is the one of the account page link, so it is named once
    return `http://localhost:${keycloak.port}${keycloak.links[0].path.replace(/\/account\/$/, "")}`;
  }

  const endpoint = (data, name) => `${issuer(data)}/protocol/openid-connect/${name}`;

  /* The apps with a logout URL: what "Sign out everywhere" calls. */
  function logoutApps(data) {
    return data.services
      .filter((s) => s.logout)
      .map((s) => ({ name: s.name, origin: `http://localhost:${s.port}`, url: `http://localhost:${s.port}${s.logout}` }));
  }

  const base64url = (bytes) => btoa(String.fromCharCode(...bytes)).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  const random = () => base64url(crypto.getRandomValues(new Uint8Array(32)));
  const challengeOf = async (verifier) => base64url(new Uint8Array(await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier))));

  /* Where to send the browser to learn whether a session exists, and what to remember until it comes back. */
  async function silentRequest(data, redirectUri) {
    const pending = { step: "auth", state: random(), verifier: random() };
    const query = new URLSearchParams({
      response_type: "code",
      client_id: CLIENT,
      redirect_uri: redirectUri,
      scope: "openid",
      prompt: "none",
      state: pending.state,
      code_challenge: await challengeOf(pending.verifier),
      code_challenge_method: "S256",
    });
    return { url: `${endpoint(data, "auth")}?${query}`, pending };
  }

  function endSessionUrl(data, idToken, redirectUri, state) {
    const query = new URLSearchParams({ id_token_hint: idToken, post_logout_redirect_uri: redirectUri, state });
    return `${endpoint(data, "logout")}?${query}`;
  }

  const tokenRequest = (data, form) =>
    fetch(endpoint(data, "token"), { method: "POST", body: new URLSearchParams(form), cache: "no-store", signal: AbortSignal.timeout(TIMEOUT_MS) });

  /* Whether Keycloak answers and knows the `portal` client with this origin: the browser lets the page read the answer
     only then. Without this a redirect could strand the user on a Keycloak error page. */
  async function ready(data) {
    try {
      await tokenRequest(data, { grant_type: "authorization_code", client_id: CLIENT, code: "none" });
      return true;
    } catch {
      return false;
    }
  }

  async function exchange(data, code, verifier, redirectUri) {
    const response = await tokenRequest(data, {
      grant_type: "authorization_code",
      client_id: CLIENT,
      code,
      code_verifier: verifier,
      redirect_uri: redirectUri,
    });
    if (!response.ok) throw new Error(`token: HTTP ${response.status}`);
    return (await response.json()).id_token;
  }

  function claims(token) {
    const binary = atob(token.split(".")[1].replace(/-/g, "+").replace(/_/g, "/"));
    return JSON.parse(new TextDecoder().decode(Uint8Array.from(binary, (c) => c.charCodeAt(0))));
  }

  /* What Keycloak sent back, if this tab asked for it: the state must be the one it left with. */
  function answer(search, pending) {
    const params = new URLSearchParams(search);
    if (!pending || params.get("state") !== pending.state) return null;
    return { step: pending.step, verifier: pending.verifier, code: params.get("code"), error: params.get("error") };
  }

  const api = { CLIENT, TIMEOUT_MS, issuer, logoutApps, challengeOf, silentRequest, endSessionUrl, ready, exchange, claims, answer };
  if (typeof module !== "undefined") module.exports = api;
  else root.session = api;
})(this);
