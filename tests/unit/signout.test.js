// "Sign out everywhere" and "who is signed in" (#447): the steps of the two pages, with Keycloak and the apps faked.
const test = require("node:test");
const assert = require("node:assert/strict");
const session = require("../../deploy/config/portal/session.js");
const signout = require("../../deploy/config/portal/signout.js");
const app = require("../../deploy/config/portal/app.js");

// the ports are arbitrary: the pages take them from services.json
const data = {
  services: [
    { id: "keycloak", name: "Keycloak", port: 1, links: [{ path: "/realms/lab/account/" }] },
    { id: "superset", name: "Superset", port: 2, logout: "/logout/" },
    { id: "grafana", name: "Grafana", port: 3, logout: "/logout" },
    { id: "trino", name: "Trino", port: 4 },
  ],
};
const PAGE = "http://localhost:9/signout.html";
const idToken = `x.${Buffer.from(JSON.stringify({ preferred_username: "analyst" })).toString("base64url")}.x`;

/* Keycloak at :1 and apps at :2 (running) and :3 (stopped). Like a browser, it refuses to show a logout answer. */
function fake(t, { keycloak = true } = {}) {
  const calls = [];
  const before = global.fetch;
  t.after(() => (global.fetch = before));
  global.fetch = async (url, options) => {
    calls.push({ url, ...options });
    if (url.startsWith("http://localhost:1/")) {
      if (!keycloak) throw new TypeError("refused");
      const code = options.body.get("code");
      return { ok: code === "good", status: code === "good" ? 200 : 400, json: async () => ({ id_token: idToken }) };
    }
    if (url.startsWith("http://localhost:3/") || options.mode === "cors") throw new TypeError("refused");
    return { type: "opaque" };
  };
  return calls;
}

function tab(search = "") {
  const kept = new Map();
  const store = { getItem: (k) => kept.get(k) ?? null, setItem: (k, v) => kept.set(k, v), removeItem: (k) => kept.delete(k) };
  const page = { search, redirectUri: PAGE, store, gone: [], go: (url) => page.gone.push(new URL(url)) };
  return page;
}

const logouts = (calls) => calls.filter((c) => c.mode === "cors").map((c) => c.url);
const ALL = ["http://localhost:2/logout/", "http://localhost:3/logout"];

test("a live session: ask without a form, end it at Keycloak, then call every app", async (t) => {
  const calls = fake(t);
  const page = tab();
  assert.equal(await signout.run(data, page), null);
  const auth = page.gone[0];
  assert.equal(auth.pathname, "/realms/lab/protocol/openid-connect/auth");
  assert.equal(auth.searchParams.get("prompt"), "none"); // it never shows a sign-in
  assert.equal(auth.searchParams.get("client_id"), "portal");
  const state = auth.searchParams.get("state");

  page.search = `?code=good&state=${state}`;
  assert.equal(await signout.run(data, page), null);
  const end = page.gone[1];
  assert.equal(end.pathname, "/realms/lab/protocol/openid-connect/logout");
  assert.equal(end.searchParams.get("id_token_hint"), idToken);
  assert.equal(end.searchParams.get("post_logout_redirect_uri"), PAGE);
  const sent = calls.find((c) => c.body?.get("code") === "good").body;
  assert.equal(await session.challengeOf(sent.get("code_verifier")), auth.searchParams.get("code_challenge"));
  assert.deepEqual(logouts(calls), []); // not before the session has ended

  page.search = `?state=${state}`;
  const result = await signout.run(data, page);
  assert.equal(result.keycloak, "ended");
  assert.deepEqual(logouts(calls), ALL);
  assert.equal(page.gone.length, 2); // and no further sign-in
  // a stopped app is reported and does not block the others
  assert.deepEqual(result.apps, [{ name: "Superset", answered: true }, { name: "Grafana", answered: false }]);
  for (const call of calls.filter((c) => c.mode === "cors")) {
    assert.equal(call.redirect, "manual");
    assert.equal(call.credentials, "include");
  }
});

test("an expired session still clears the apps", async (t) => {
  const calls = fake(t);
  const page = tab();
  await signout.run(data, page);
  page.search = `?error=login_required&state=${page.gone[0].searchParams.get("state")}`;
  assert.equal((await signout.run(data, page)).keycloak, "ended");
  assert.deepEqual(logouts(calls), ALL);
});

test("without Keycloak the apps are cleared and the page says the session may be open", async (t) => {
  const calls = fake(t, { keycloak: false });
  const page = tab();
  assert.equal((await signout.run(data, page)).keycloak, "unreachable");
  assert.deepEqual(page.gone, []);
  assert.deepEqual(logouts(calls), ALL);
});

test("parameters the tab did not ask for claim nothing and do not loop", async (t) => {
  fake(t);
  for (const search of ["?state=forged", "?code=good&state=forged", "?error=login_required&state=forged"]) {
    const page = tab(search);
    assert.equal((await signout.run(data, page)).keycloak, "unconfirmed", search);
    assert.deepEqual(page.gone, []);
  }
});

test("the overview asks who is signed in once and never loops", async (t) => {
  fake(t);
  const page = { ...tab(), redirectUri: "http://localhost:9/", session };
  page.go = (url) => page.gone.push(new URL(url));
  assert.equal(await app.whoAmI(data, page), null);
  assert.equal(page.gone[0].searchParams.get("prompt"), "none");
  const state = page.gone[0].searchParams.get("state");
  page.search = `?code=good&state=${state}`;
  assert.equal(await app.whoAmI(data, page), "Signed in as analyst");
  assert.equal(await app.whoAmI(data, page), "Sign-in state unknown"); // the answer counts once
  assert.equal(page.gone.length, 1);

  await app.whoAmI(data, Object.assign(page, { search: "" }));
  page.search = `?error=login_required&state=${page.gone[1].searchParams.get("state")}`;
  assert.equal(await app.whoAmI(data, page), "Not signed in");
});

test("the overview stays put while Keycloak is away", async (t) => {
  fake(t, { keycloak: false });
  const page = { ...tab(), session };
  assert.equal(await app.whoAmI(data, page), "Sign-in state unknown");
  assert.deepEqual(page.gone, []);
});
