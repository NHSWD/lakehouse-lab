/* The overview page: catalogue (services.json), the cards of the plant's machines, reachability checks and command bar. */
(function (root) {
  "use strict";

  const EVERY_MS = 10000;
  const TIMEOUT_MS = 4000;
  const LABELS = { checking: "Checking", up: "Reachable", down: "Not reachable", unchecked: "Not checked" };

  /* A link to a forwarded service. Always `localhost`: the sign-in redirects use that name. */
  function serviceUrl(item, path) {
    return `${item.scheme || "http"}://localhost:${item.port}${path ?? item.path ?? ""}`;
  }

  /* What must answer for an entry to count as reachable: its own probe and those of `needs`. */
  function probeUrls(item) {
    if (!item.probe) return [];
    return [item, ...(item.needs || []).map((n) => ({ ...n, scheme: item.scheme }))].map((n) => serviceUrl(n, n.probe));
  }

  /* results: probe URL -> true or false; a URL not asked yet is missing. */
  function stateOf(item, results) {
    const urls = probeUrls(item);
    if (!urls.length) return "unchecked";
    if (urls.some((u) => results[u] === false)) return "down";
    return urls.every((u) => results[u] === true) ? "up" : "checking";
  }

  /* The state of every entry, by id. */
  function states(data, results) {
    const out = {};
    for (const item of data.services) out[item.id] = stateOf(item, results);
    return out;
  }

  /* "N of M reachable" over every UI that is checked. */
  function summary(data, byId) {
    const checked = data.services.filter((i) => i.probe);
    return { up: checked.filter((i) => byId[i.id] === "up").length, total: checked.length };
  }

  function fixCommands(item) {
    const profiles = item.profiles.join(",");
    return [`make up PROFILES=${profiles}`, `make forward PROFILES=${profiles}`];
  }

  const docUrl = (data, doc) => `${data.repo}/blob/main/${doc.path}`;

  /* Everything the command bar finds. `url` entries open, `copy` entries go to the clipboard. */
  function buildIndex(data) {
    const out = [];
    const commands = new Map();
    const command = (text, about) => commands.set(text, { title: text, kind: "command", about, copy: text });
    for (const s of data.services) {
      out.push({ title: s.name, kind: "service", about: s.text, ...(s.ui === false ? { copy: serviceUrl(s) } : { url: serviceUrl(s) }) });
      for (const l of s.links || []) {
        out.push({ title: `${s.name}: ${l.name}`, kind: "deep link", about: "", url: serviceUrl(s, l.path) });
      }
      for (const c of fixCommands(s)) command(c, `for ${s.name}`);
      if (s.command) command(s.command, `for ${s.name}`);
    }
    for (const e of data.endpoints) {
      out.push({ title: e.name, kind: "endpoint", about: e.text, copy: serviceUrl(e) });
      for (const c of fixCommands(e)) command(c, `for ${e.name}`);
    }
    for (const d of data.docs) out.push({ title: d.name, kind: "document", about: d.path, url: docUrl(data, d) });
    for (const d of data.demos) command(d.command, d.text);
    return [...out, ...commands.values()];
  }

  /* Entries that hold every word of the query; a match in the title ranks first, at its start before elsewhere. */
  function search(entries, query) {
    const words = query.toLowerCase().split(/\s+/).filter(Boolean);
    const rank = (e) => {
      const title = e.title.toLowerCase();
      const text = `${title} ${e.kind} ${e.about} ${e.copy || ""}`.toLowerCase();
      if (!words.every((w) => text.includes(w))) return -1;
      if (!words.length) return 1;
      if (title.startsWith(words.join(" "))) return 0;
      return words.every((w) => title.includes(w)) ? 1 : 2;
    };
    return entries
      .map((e) => [rank(e), e])
      .filter(([r]) => r >= 0)
      .sort((a, b) => a[0] - b[0])
      .map(([, e]) => e);
  }

  /* A deep link's name, short enough for a panel. */
  const chipName = (name) => name.replace(/ \(.*\)$/, "").replace(/ dashboard$/, "");

  const median = (times) => (times.length ? [...times].sort((a, b) => a - b)[times.length >> 1] : null);

  /* The points of a reply-time line in a box of `width` by `height`; no answer counts as zero. */
  function sparkline(history, width, height) {
    const values = history.length < 2 ? [history[0] ?? 0, history[0] ?? 0] : history;
    const top = Math.max(...values, 1);
    return values.map((v, i) => `${+((i * width) / (values.length - 1)).toFixed(1)},${+(height - (v / top) * height).toFixed(1)}`).join(" ");
  }

  /* ---- the page ---- */

  const $ = (id) => document.getElementById(id);

  function el(tag, props = {}, ...children) {
    const node = document.createElement(tag);
    for (const [key, value] of Object.entries(props)) {
      if (value === undefined) continue;
      if (key.startsWith("data-") || key.startsWith("aria-") || key === "role") node.setAttribute(key, value);
      else node[key] = value;
    }
    node.append(...children.filter((c) => c !== null && c !== undefined && c !== false));
    return node;
  }

  const external = (href, text, props = {}) => el("a", { href, target: "_blank", rel: "noopener", ...props }, text);

  let toastTimer = 0;
  function toast(text) {
    $("toast").textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => ($("toast").textContent = ""), 2200);
  }

  function copy(text) {
    const failed = () => toast("Copy failed: select the text instead");
    if (!navigator.clipboard) return failed();
    navigator.clipboard.writeText(text).then(() => toast(`Copied: ${text}`), failed);
  }

  function copyButton(text, about) {
    const button = el("button", { type: "button", className: "copy" }, el("code", {}, text));
    if (about) button.append(el("span", {}, about));
    button.append(el("span", {}, "copy"));
    button.addEventListener("click", () => copy(text));
    return button;
  }

  const fix = (item) => el("div", { className: "fix" }, ...fixCommands(item).map((c) => copyButton(c)));

  const varList = (item) =>
    item.vars && item.vars.length
      ? el("ul", { className: "vars", "aria-label": "Variables in .env" }, ...item.vars.map((v) => el("li", {}, el("code", {}, v))))
      : null;

  const SVG = "http://www.w3.org/2000/svg";

  function trend() {
    const svg = document.createElementNS(SVG, "svg");
    svg.setAttribute("viewBox", "0 -1 74 16");
    svg.setAttribute("preserveAspectRatio", "none");
    svg.setAttribute("aria-hidden", "true");
    svg.append(document.createElementNS(SVG, "polyline"));
    return svg;
  }

  /* A UI's name opens it; without a web page it copies the address. It covers the whole machine. */
  function title(service) {
    if (service.ui !== false) return external(serviceUrl(service), service.name, { className: "open" });
    const button = el("button", { type: "button", className: "open", title: `Copy ${serviceUrl(service)}` }, service.name);
    button.addEventListener("click", () => copy(serviceUrl(service)));
    return button;
  }

  /* A machine with a UI: its name over the drawing, and its card while pointed at or focused. */
  function node(service) {
    return el(
      "article",
      { className: `node shape-${service.shape} tone-${service.tone}`, "data-id": service.id, "data-state": "checking" },
      el("h3", {}, el("i", { className: "led" }), title(service)),
      el(
        "div",
        { className: "card" },
        el("p", { className: "head" }, el("b", {}, service.name), el("span", { className: "timing" }, LABELS.checking)),
        el("p", { className: "role" }, service.short),
        el("div", { className: "meter" }, el("span", {}, `:${service.port}`), trend()),
        el("p", { className: "who" }, service.who),
        el("p", {}, service.text),
        el("p", { className: "role" }, service.hint),
        varList(service),
        service.command ? copyButton(service.command) : null,
        service.links && service.links.length
          ? el("div", { className: "chips" }, ...service.links.map((l) => external(serviceUrl(service, l.path), chipName(l.name), { title: l.name })))
          : null,
        fix(service),
      ),
    );
  }

  function render(data) {
    $("nodes").append(...data.services.map(node));
  }

  /* ---- the command bar ---- */

  function buildBar(data) {
    const dialog = $("bar"), input = $("query"), list = $("results");
    const index = buildIndex(data);
    let found = [];
    let chosen = 0;

    function choose(i) {
      chosen = found.length ? (i + found.length) % found.length : 0;
      [...list.children].forEach((li, n) => li.setAttribute("aria-selected", String(n === chosen)));
      const current = list.children[chosen];
      if (current) {
        input.setAttribute("aria-activedescendant", current.id);
        current.scrollIntoView({ block: "nearest" });
      } else input.removeAttribute("aria-activedescendant");
    }

    function go(entry) {
      if (!entry) return;
      dialog.close();
      if (entry.url) window.open(entry.url, "_blank", "noopener");
      else copy(entry.copy);
    }

    function filter() {
      found = search(index, input.value);
      list.replaceChildren(
        ...found.map((e, i) => {
          const li = el("li", { id: `result-${i}`, role: "option" }, el("span", {}, e.title), el("span", { className: "kind" }, e.copy ? `${e.kind} · copy` : e.kind));
          li.addEventListener("click", () => go(e));
          li.addEventListener("pointermove", () => choose(i));
          return li;
        }),
      );
      choose(0);
    }

    function show() {
      if (dialog.open) return;
      input.value = "";
      dialog.showModal();
      filter();
    }

    $("open-bar").addEventListener("click", show);
    input.addEventListener("input", filter);
    input.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") choose(chosen + 1);
      else if (e.key === "ArrowUp") choose(chosen - 1);
      else if (e.key === "Enter") go(found[chosen]);
      else return;
      e.preventDefault();
    });
    dialog.addEventListener("click", (e) => {
      if (e.target === dialog) dialog.close(); // the backdrop
    });
    document.addEventListener("keydown", (e) => {
      const slash = e.key === "/" && !e.metaKey && !e.ctrlKey && !e.target.closest("input, textarea");
      const k = e.key.toLowerCase() === "k" && (e.metaKey || e.ctrlKey);
      if (!slash && !k) return;
      e.preventDefault();
      show();
    });
  }

  /* ---- who is signed in (session.js): a redirect to Keycloak and straight back, without a sign-in form ---- */

  const WHO_KEY = "portal-who";

  /* The line that says who is signed in, or null when the browser leaves to ask. `page` is {search, redirectUri,
     store, go, session}. */
  async function whoAmI(data, page) {
    const { session } = page;
    const pending = JSON.parse(page.store.getItem(WHO_KEY) || "null");
    page.store.removeItem(WHO_KEY);
    const back = session.answer(page.search, pending);
    if (back && back.code) {
      try {
        const token = await session.exchange(data, back.code, back.verifier, page.redirectUri);
        return `Signed in as ${session.claims(token).preferred_username}`;
      } catch {
        return "Sign-in state unknown";
      }
    }
    if (back && back.error === "login_required") return "Not signed in";
    // parameters this tab did not ask for, or Keycloak away: no redirect, so it can neither loop nor strand the page
    if (new URLSearchParams(page.search).has("state") || !(await session.ready(data))) return "Sign-in state unknown";
    const request = await session.silentRequest(data, page.redirectUri);
    page.store.setItem(WHO_KEY, JSON.stringify(request.pending));
    page.go(request.url);
    return null;
  }

  async function showWho(data) {
    const search = location.search;
    const line = await whoAmI(data, {
      search,
      redirectUri: `${location.origin}/`,
      store: sessionStorage,
      go: (url) => location.replace(url),
      session: root.session,
    });
    if (line === null) return;
    if (search) history.replaceState(null, "", location.pathname);
    $("who").textContent = line;
  }

  /* ---- the checks: by the browser, because what counts is what the user can open ---- */

  async function probe(url) {
    const started = performance.now();
    try {
      // no-cors: any answer resolves (its content stays unreadable); no cookies are sent
      await fetch(url, { mode: "no-cors", credentials: "omit", cache: "no-store", signal: AbortSignal.timeout(TIMEOUT_MS) });
      return { ok: true, ms: Math.round(performance.now() - started) };
    } catch {
      return { ok: false, ms: null };
    }
  }

  function watch(data, redraw) {
    const results = {};
    const times = {}; // probe URL -> ms, null without an answer
    const history = {};
    const items = data.services;
    const urls = [...new Set(items.flatMap(probeUrls))];
    let running = false;

    function apply() {
      const byId = states(data, results);
      for (const node of document.querySelectorAll("[data-id]")) {
        const state = byId[node.dataset.id];
        node.dataset.state = state;
      }
      const { up, total } = summary(data, byId);
      $("count").textContent = up;
      $("verdict").textContent = `${up} of ${total}`;
      $("ring").style.setProperty("--p", total ? (100 * up) / total : 0);
      $("ring").dataset.all = String(up === total);
      redraw(byId);
      return byId;
    }

    async function round() {
      if (running || document.hidden) return;
      running = true;
      await Promise.all(
        urls.map(async (url) => {
          const r = await probe(url);
          results[url] = r.ok;
          times[url] = r.ms;
          apply(); // each machine lights up as its own check returns
        }),
      );
      const byId = apply();
      for (const item of items.filter((i) => i.probe)) {
        const ms = byId[item.id] === "up" ? times[probeUrls(item)[0]] : null;
        const node = document.querySelector(`[data-id="${item.id}"]`);
        node.querySelector(".timing").textContent = ms === null ? "offline" : `${ms} ms`;
        const line = node.querySelector("polyline");
        history[item.id] = [...(history[item.id] || []), ms ?? 0].slice(-20);
        line.setAttribute("points", sparkline(history[item.id], 74, 14));
      }
      const middle = median(Object.values(times).filter((ms) => ms !== null));
      $("rtt").textContent = middle === null ? "no answer" : `${middle} ms`;
      running = false;
    }

    setInterval(round, EVERY_MS);
    document.addEventListener("visibilitychange", round);
    round();
  }

  async function main() {
    try {
      const response = await fetch("services.json");
      if (!response.ok) throw new Error(`services.json: HTTP ${response.status}`);
      const data = await response.json();
      render(data);
      buildBar(data);
      watch(data, root.plant.build(data, $("plant")));
      showWho(data).catch(() => ($("who").textContent = "Sign-in state unknown"));
    } catch (error) {
      $("failure").textContent = `The page could not load: ${error.message}`;
      $("failure").hidden = false;
      throw error;
    }
  }

  const api = { serviceUrl, probeUrls, stateOf, states, summary, chipName, median, sparkline, fixCommands, docUrl, buildIndex, search, whoAmI, WHO_KEY, LABELS };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
