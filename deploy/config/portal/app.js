/* The overview page: catalogue (services.json), panels, reachability checks and command bar. */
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
    for (const item of [...data.services, ...data.endpoints]) out[item.id] = stateOf(item, results);
    return out;
  }

  /* "N of M reachable" over every entry that is checked. */
  function summary(data, byId) {
    const checked = [...data.services, ...data.endpoints].filter((i) => i.probe);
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
      out.push({ title: s.name, kind: "service", about: s.text, url: serviceUrl(s) });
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

  /* The stages in order, each with its services and what is planned there. */
  function staged(data) {
    return data.stages.map((stage) => ({
      ...stage,
      services: data.services.filter((s) => s.stage === stage.id),
      planned: data.planned.filter((p) => p.stage === stage.id),
    }));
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

  /* The arrows to draw: the data's way always, the rest while one of its ends is the active service. */
  function shownLinks(links, active) {
    return links.filter((l) => !l.kind || l.from === active || l.to === active);
  }

  /* An SVG path from the edge of box `a` to the facing edge of box `b`: sideways where they stand apart, else up or down. */
  function curve(a, b) {
    const sideways = b.left >= a.right || a.left >= b.right;
    if (sideways) {
      const forward = b.left >= a.right;
      const x1 = forward ? a.right : a.left, x2 = forward ? b.left : b.right;
      const y1 = (a.top + a.bottom) / 2, y2 = (b.top + b.bottom) / 2, middle = (x1 + x2) / 2;
      return `M${x1},${y1} C${middle},${y1} ${middle},${y2} ${x2},${y2}`;
    }
    const down = b.top >= a.bottom;
    const y1 = down ? a.bottom : a.top, y2 = down ? b.top : b.bottom;
    const x1 = (a.left + a.right) / 2, x2 = (b.left + b.right) / 2, middle = (y1 + y2) / 2;
    return `M${x1},${y1} C${x1},${middle} ${x2},${middle} ${x2},${y2}`;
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

  function panel(service) {
    return el(
      "article",
      { className: "panel", "data-id": service.id, "data-state": "checking" },
      el(
        "div",
        { className: "face" },
        el("h3", {}, el("i", { className: "led" }), external(serviceUrl(service), service.name), el("span", { className: "timing" }, LABELS.checking)),
        el("p", { className: "role" }, service.short),
        el("div", { className: "meta" }, el("span", {}, `:${service.port}`), trend()),
        el(
          "details",
          {},
          el("summary", {}, service.who),
          el("p", {}, service.text),
          el("p", {}, service.hint),
          varList(service),
          service.command ? copyButton(service.command) : null,
        ),
        service.links && service.links.length
          ? el("div", { className: "chips" }, ...service.links.map((l) => external(serviceUrl(service, l.path), chipName(l.name), { title: l.name })))
          : null,
        fix(service),
      ),
    );
  }

  /* The arrows lie over the panels and take no clicks. */
  function wire(data) {
    const main = document.querySelector("main");
    const svg = $("wires");
    let active = null;
    let waiting = 0;
    const node = (id) => document.querySelector(`.panel[data-id="${id}"]`);

    function draw() {
      const origin = main.getBoundingClientRect();
      const box = (id) => {
        const r = node(id).getBoundingClientRect();
        return { left: r.left - origin.left, right: r.right - origin.left, top: r.top - origin.top, bottom: r.bottom - origin.top };
      };
      const shown = shownLinks(data.links, active);
      svg.querySelector("g").replaceChildren(
        ...shown.map((link) => {
          const kind = link.kind || "data";
          const path = document.createElementNS(SVG, "path");
          const down = [link.from, link.to].some((id) => node(id).dataset.state === "down");
          const near = link.from === active || link.to === active;
          path.setAttribute("d", curve(box(link.from), box(link.to)));
          path.setAttribute("class", `${kind}${down ? " broken" : ""}${near ? " near" : ""}`);
          path.setAttribute("marker-end", `url(#tip-${down ? "broken" : kind})`);
          return path;
        }),
      );
      const related = new Set(active ? shown.filter((l) => l.from === active || l.to === active).flatMap((l) => [l.from, l.to]) : []);
      for (const { id } of data.services) node(id).classList.toggle("faded", Boolean(active) && id !== active && !related.has(id));
    }

    // a short rest, so that crossing a panel on the way elsewhere changes nothing
    const activate = (id, after) => {
      clearTimeout(waiting);
      waiting = setTimeout(() => ((active = id), draw()), after);
    };
    for (const { id } of data.services) {
      node(id).addEventListener("pointerenter", () => activate(id, 120));
      node(id).addEventListener("pointerleave", () => activate(null, 250));
      node(id).addEventListener("focusin", () => activate(id, 0));
      node(id).addEventListener("focusout", () => activate(null, 250));
    }
    const observer = new ResizeObserver(draw);
    for (const target of [main, ...document.querySelectorAll(".panel")]) observer.observe(target);
    document.fonts.ready.then(draw);
    return draw;
  }

  function endpointChip(endpoint) {
    const address = serviceUrl(endpoint);
    const state = endpoint.probe ? "checking" : "unchecked";
    const button = el(
      "button",
      { type: "button", "data-id": endpoint.id, "data-state": state, title: `${LABELS[state]}. Copy ${address}` },
      el("i", { className: "led" }),
      `${endpoint.name} :${endpoint.port}`,
    );
    button.addEventListener("click", () => copy(address));
    return button;
  }

  function endpointDetail(endpoint) {
    return el(
      "div",
      {},
      el("dt", {}, endpoint.name),
      el("dd", {}, el("code", {}, serviceUrl(endpoint)), el("p", {}, endpoint.text), endpoint.hint ? el("p", {}, endpoint.hint) : null, varList(endpoint)),
    );
  }

  function render(data) {
    staged(data).forEach((stage) => {
      const panels = stage.services.map(panel);
      const planned = stage.planned.map((p) => el("div", { className: "planned" }, el("b", {}, p.name), p.text));
      const title = el("h2", {}, stage.name);
      const section = el("section", { className: `stage tone-${stage.id}` }, title, el("div", { className: "stack" }, ...panels, ...planned));
      if (stage.rail) return $("rails").append(section);
      title.append(el("span", {}, `0${$("stages").children.length + 1}`));
      $("stages").append(section);
    });
    $("ports").append(...data.endpoints.map(endpointChip));
    $("endpoint-details").append(...data.endpoints.map(endpointDetail));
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
    const items = [...data.services, ...data.endpoints];
    const urls = [...new Set(items.flatMap(probeUrls))];
    let running = false;

    function apply() {
      const byId = states(data, results);
      for (const node of document.querySelectorAll("[data-id]")) {
        const state = byId[node.dataset.id];
        node.dataset.state = state;
        if (node.title) node.title = node.title.replace(/^[^.]+/, LABELS[state]);
      }
      const { up, total } = summary(data, byId);
      $("count").textContent = up;
      $("verdict").textContent = `${up} of ${total}`;
      $("ring").style.setProperty("--p", total ? (100 * up) / total : 0);
      $("ring").dataset.all = String(up === total);
      redraw();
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
          apply(); // each service lights up as its own check returns
        }),
      );
      const byId = apply();
      for (const service of data.services.filter((s) => s.probe)) {
        const node = document.querySelector(`.panel[data-id="${service.id}"]`);
        const ms = byId[service.id] === "up" ? times[probeUrls(service)[0]] : null;
        node.querySelector(".timing").textContent = ms === null ? "offline" : `${ms} ms`;
        history[service.id] = [...(history[service.id] || []), ms ?? 0].slice(-20);
        node.querySelector("polyline").setAttribute("points", sparkline(history[service.id], 74, 14));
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
      watch(data, wire(data));
    } catch (error) {
      $("failure").textContent = `The page could not load: ${error.message}`;
      $("failure").hidden = false;
      throw error;
    }
  }

  const api = { serviceUrl, probeUrls, stateOf, states, summary, staged, shownLinks, curve, chipName, median, sparkline, fixCommands, docUrl, buildIndex, search, LABELS };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
