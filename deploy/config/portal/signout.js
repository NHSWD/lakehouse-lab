/* "Sign out everywhere": ends the Keycloak session, then calls the logout URL of every app. It never signs in again by
   itself: the only request to Keycloak's sign-in carries prompt=none. */
(function (root) {
  "use strict";

  const KEY = "portal-signout";
  const session = typeof module !== "undefined" ? require("./session.js") : root.session;

  const KEYCLOAK = {
    ended: "Your Keycloak session has ended.",
    unreachable: "Keycloak did not answer, so your session there may still be open: an app can then sign you straight back in.",
    unconfirmed: "The sign-out at Keycloak could not be confirmed. Run it again.",
  };

  /* A logout call must not follow redirects: a proxy redirects to Keycloak, which would sign straight back in while a
     session is alive. The browser refuses to show the answer (no CORS headers) but has taken its cookies. */
  async function signOutApp(app) {
    const options = () => ({ cache: "no-store", signal: AbortSignal.timeout(session.TIMEOUT_MS) });
    const answered = fetch(`${app.origin}/`, { mode: "no-cors", credentials: "omit", ...options() }).then(
      () => true,
      () => false,
    );
    await fetch(app.url, { mode: "cors", redirect: "manual", credentials: "include", ...options() }).catch(() => {});
    return { name: app.name, answered: await answered };
  }

  /* One step of the flow. `page` is {search, redirectUri, store, go}. Returns null when the browser leaves for
     Keycloak, else what happened. */
  async function run(data, page) {
    const pending = JSON.parse(page.store.getItem(KEY) || "null");
    page.store.removeItem(KEY);
    const back = session.answer(page.search, pending);
    const leave = (next, url) => {
      page.store.setItem(KEY, JSON.stringify(next));
      page.go(url);
      return null;
    };
    let keycloak;
    if (back && back.step === "ending") keycloak = "ended";
    else if (back && back.code) {
      try {
        const token = await session.exchange(data, back.code, back.verifier, page.redirectUri);
        return leave({ step: "ending", state: pending.state }, session.endSessionUrl(data, token, page.redirectUri, pending.state));
      } catch {
        keycloak = "unreachable";
      }
    } else if (back) keycloak = back.error === "login_required" ? "ended" : "unconfirmed";
    // parameters this tab did not ask for: never start over, or a browser that keeps nothing would loop
    else if (new URLSearchParams(page.search).has("state")) keycloak = "unconfirmed";
    else if (await session.ready(data)) {
      const request = await session.silentRequest(data, page.redirectUri);
      return leave(request.pending, request.url);
    } else keycloak = "unreachable";
    return { keycloak, apps: await Promise.all(session.logoutApps(data).map(signOutApp)) };
  }

  function show(result) {
    const complete = result.keycloak === "ended";
    document.getElementById("headline").textContent = complete ? "Signed out" : "Sign-out not complete";
    document.getElementById("keycloak").textContent = KEYCLOAK[result.keycloak];
    document.getElementById("apps").replaceChildren(
      ...result.apps.map((app) => {
        const item = document.createElement("li");
        item.textContent = `${app.name}: ${app.answered ? "sign-out sent" : "did not answer (not running?)"}`;
        return item;
      }),
    );
    document.getElementById("result").hidden = false;
  }

  async function main() {
    try {
      const response = await fetch("services.json");
      if (!response.ok) throw new Error(`services.json: HTTP ${response.status}`);
      const result = await run(await response.json(), {
        search: location.search,
        redirectUri: `${location.origin}${location.pathname}`,
        store: sessionStorage,
        go: (url) => location.replace(url),
      });
      if (!result) return;
      history.replaceState(null, "", location.pathname);
      show(result);
    } catch (error) {
      document.getElementById("headline").textContent = `Sign-out failed: ${error.message}`;
      throw error;
    }
  }

  const api = { KEY, KEYCLOAK, signOutApp, run };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
