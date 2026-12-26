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

  /* ---- who is signed in: the sign-in proxy in front of this page (ADR-0017) knows ---- */

  /* The signed-in persona and its realm roles (the proxy lists them as `role:<name>` groups). */
  async function whoAmI(request) {
    const nobody = (line) => ({ name: "", roles: [], line });
    try {
      const response = await request("oauth2/userinfo", { cache: "no-store" });
      if (response.status === 401) return nobody("Not signed in"); // the session ended since the page loaded
      if (!response.ok) return nobody("Sign-in state unknown");
      const user = await response.json();
      const name = user.preferredUsername || user.user;
      const roles = (user.groups || []).filter((g) => g.startsWith("role:")).map((g) => g.slice(5));
      return { name, roles, line: `Signed in as ${name}` };
    } catch {
      return nobody("Sign-in state unknown");
    }
  }

  /* Whether a line of `points` runs through the middle of one of the `machines`. */
  const crosses = (points, machines) =>
    points.slice(1).some(([bx, by], i) => {
      const [ax, ay] = points[i];
      return machines.some(({ x, y }) => Math.hypot(x - Math.max(Math.min(ax, bx), Math.min(x, Math.max(ax, bx))), y - Math.max(Math.min(ay, by), Math.min(y, Math.max(ay, by)))) < 40);
    });

  const clamp = (value, low, high) => Math.min(Math.max(value, low), high);

  /* Where a line meets `end`: a machine's middle, or the point of a closed box nearest to the other end. */
  const meets = (end, other) => (end.box ? { x: clamp(other.x, end.box.x, end.box.x + end.box.w), y: clamp(other.y, end.box.y, end.box.y + end.box.h) } : end);

  /* A new line between two machines or boxes: one corner, the one that runs through no other machine's place. */
  function route(start, end, machines) {
    const from = meets(start, meets(end, start));
    const to = meets(end, from);
    const others = machines.filter((m) => m !== from && m !== to);
    const ways = [[to.x, from.y], [from.x, to.y]].map((corner) =>
      [[from.x, from.y], corner, [to.x, to.y]].filter(([x, y], i, all) => !i || x !== all[i - 1][0] || y !== all[i - 1][1]),
    );
    return ways.find((way) => !crosses(way, others)) || ways[0];
  }

  /* The lines between what is shown. Where a flow passes hidden machines, what is shown on either side gets a line of its
     own; a flow with nothing shown beyond them is not drawn. A machine in a closed box (`boxes`: machine id -> box) takes
     its lines to the box's frame. A line's `onward` names where what it carries goes on to from its end (default: along
     every line that starts there). */
  function joined(links, machines, hidden, boxes) {
    const at = Object.fromEntries([...machines.filter((m) => m.id), ...boxes.values()].map((m) => [m.id, m]));
    const end = (id) => boxes.get(id)?.id || id;
    const all = links.map((l) => ({ ...l, from: end(l.from), to: end(l.to), onward: l.onward?.map(end), moved: boxes.has(l.from) || boxes.has(l.to) }));
    const out = [];
    const drawn = new Set();
    function add(from, to, link, path) {
      if (from === to || drawn.has(`${from} ${to}`)) return;
      drawn.add(`${from} ${to}`);
      out.push({ from, to, tone: link.tone, path: path || route(at[from], at[to], machines) });
    }
    for (const l of all) if (!hidden.has(l.from) && !hidden.has(l.to)) add(l.from, l.to, l, l.moved ? undefined : l.path);
    function follow(from, link, seen) {
      for (const next of all) {
        if (next.from !== link.to || (link.onward && !link.onward.includes(next.to)) || seen.has(next.to)) continue;
        seen.add(next.to);
        if (hidden.has(next.to)) follow(from, next, seen);
        else add(from, next.to, next);
      }
    }
    for (const link of all) if (!hidden.has(link.from) && hidden.has(link.to)) follow(link.from, link, new Set([link.to]));
    // into a box and out of it again would be two lines on one spot: the one that leaves the box stays
    const closed = new Set([...boxes.values()].map((b) => b.id));
    return out.filter((l) => !(closed.has(l.to) && drawn.has(`${l.to} ${l.from}`)));
  }

  const within = (m, z) => m.x > z.x && m.x < z.x + z.w && m.y > z.y && m.y < z.y + z.h;

  /* The catalogue without what this persona cannot get into (services.toml `roles`, `refused`): a hidden machine leaves
     no trace. A zone that `closes` is a closed box, its machines unseen, unless the persona gets into a UI that stands in
     it, or, where none does, holds one of the zone's `roles`. It filters the page only: every app enforces its own access.
     Who is unknown gets only what is not limited. */
  function forUser(data, user) {
    const may = (item) => {
      if (!item.roles && !item.refused) return true;
      if (!user.name || (item.refused || []).includes(user.name)) return false;
      return !item.roles || item.roles.some((role) => user.roles.includes(role));
    };
    const services = data.services.filter(may).map((s) => (s.links ? { ...s, links: s.links.filter(may) } : s));
    const shut = data.zones.filter((z) => {
      if (!z.closes) return false;
      const inside = data.services.filter((s) => within(s, z));
      return inside.length ? !inside.some(may) : !may(z);
    });
    const boxes = new Map();
    for (const [i, z] of shut.entries()) {
      const box = { id: `box ${i}`, box: z, x: z.x + z.w / 2, y: z.y + z.h / 2 };
      for (const m of data.fixtures) if (within(m, z)) boxes.set(m.id, box);
    }
    const fixtures = data.fixtures.filter((m) => !boxes.has(m.id) && may(m));
    const hidden = new Set([...data.services, ...data.fixtures].filter((m) => !boxes.has(m.id) && !may(m)).map((m) => m.id));
    const links = joined(data.links, [...data.fixtures, ...data.services, ...data.planned], hidden, boxes);
    // every frame and caption stays, also one that names a UI this persona does not see
    const zones = data.zones.map((z) => ({ ...z, closed: shut.includes(z) }));
    return { ...data, zones, fixtures, services, endpoints: data.endpoints.filter(may), links };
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
      const user = await whoAmI(fetch.bind(root));
      $("who").textContent = user.line;
      const data = forUser(await response.json(), user);
      render(data);
      buildBar(data);
      watch(data, root.plant.build(data, $("plant")));
    } catch (error) {
      $("failure").textContent = `The page could not load: ${error.message}`;
      $("failure").hidden = false;
      throw error;
    }
  }

  const api = { serviceUrl, probeUrls, stateOf, states, summary, chipName, median, sparkline, fixCommands, docUrl, buildIndex, search, whoAmI, forUser, LABELS };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
