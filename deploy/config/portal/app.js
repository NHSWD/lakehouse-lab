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
    return links.filter((l) => !l.kind || l.always || l.from === active || l.to === active);
  }

  /* An SVG path from the edge of box `a` to the facing edge of box `b`: sideways where they stand apart, else up or down.
     `sway` bends its two halves to opposite sides, which makes a tentacle writhe while both ends hold still. */
  function curve(a, b, sway = 0) {
    const sideways = b.left >= a.right || a.left >= b.right;
    if (sideways) {
      const forward = b.left >= a.right;
      const x1 = forward ? a.right : a.left, x2 = forward ? b.left : b.right;
      const y1 = (a.top + a.bottom) / 2, y2 = (b.top + b.bottom) / 2, middle = (x1 + x2) / 2;
      return `M${x1},${y1} C${middle},${y1 + sway} ${middle},${y2 - sway} ${x2},${y2}`;
    }
    const down = b.top >= a.bottom;
    const y1 = down ? a.bottom : a.top, y2 = down ? b.top : b.bottom;
    const x1 = (a.left + a.right) / 2, x2 = (b.left + b.right) / 2, middle = (y1 + y2) / 2;
    return `M${x1},${y1} C${x1 + sway},${middle} ${x2 - sway},${middle} ${x2},${y2}`;
  }

  /* An arm from the bottom of box `a` to the bottom of box `b`, dipping below both. */
  function under(a, b, sway = 0) {
    const x1 = (a.left + a.right) / 2, x2 = (b.left + b.right) / 2, low = Math.max(a.bottom, b.bottom) + 72 + sway;
    return `M${x1},${a.bottom} C${x1},${low} ${x2},${low} ${x2},${b.bottom}`;
  }

  /* The armour of an arm: overlapping plates along the cubic path `d`, thinner towards the claw, a hooked barb on every
     third plate, on alternating sides. One path, so that redrawing it on every frame stays cheap. */
  function armor(d, step = 8) {
    const [x0, y0, x1, y1, x2, y2, x3, y3] = d.match(/-?\d+(\.\d+)?/g).map(Number);
    const at = (t, a, b, c, e) => (1 - t) ** 3 * a + 3 * (1 - t) ** 2 * t * b + 3 * (1 - t) * t * t * c + t ** 3 * e;
    const points = Array.from({ length: 41 }, (_, i) => [at(i / 40, x0, x1, x2, x3), at(i / 40, y0, y1, y2, y3)]);
    const lengths = [0];
    for (let i = 1; i < points.length; i++) lengths.push(lengths[i - 1] + Math.hypot(points[i][0] - points[i - 1][0], points[i][1] - points[i - 1][1]));
    const total = lengths[40];
    let out = "";
    for (let s = step, n = 0, i = 1; s < total - step; s += step, n++) {
      while (lengths[i] < s) i++;
      const [ax, ay] = points[i - 1], [bx, by] = points[i];
      const piece = lengths[i] - lengths[i - 1] || 1, ux = (bx - ax) / piece, uy = (by - ay) / piece;
      const px = ax + ux * (s - lengths[i - 1]), py = ay + uy * (s - lengths[i - 1]);
      const wide = 4 - 2 * (s / total);
      // `along` runs with the arm, `side` across it
      const p = (along, side) => `${(px + ux * along - uy * side).toFixed(1)},${(py + uy * along + ux * side).toFixed(1)}`;
      out += `M${p(-4, -wide * 0.6)}L${p(2.5, -wide)}L${p(4.5, 0)}L${p(2.5, wide)}L${p(-4, wide * 0.6)}L${p(-1.5, 0)}Z`;
      if (n % 3 === 1) {
        const flip = n % 2 ? 1 : -1;
        out += `M${p(-3, flip * wide * 0.8)}L${p(-7, flip * (wide + 3.5))}L${p(2, flip * wide)}Z`;
      }
    }
    return out;
  }

  /* The first part `k` (0 to 1) of the cubic path `d`: an arm on its way out (de Casteljau). */
  function reach(d, k) {
    if (k >= 1) return d;
    const [x0, y0, x1, y1, x2, y2, x3, y3] = d.match(/-?\d+(\.\d+)?/g).map(Number);
    const mix = (a, b) => [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k];
    const a = [x0, y0], b = [x1, y1], c = [x2, y2], e = [x3, y3];
    const ab = mix(a, b), bc = mix(b, c), ce = mix(c, e), abc = mix(ab, bc), bce = mix(bc, ce);
    const text = (p) => p.map((v) => +v.toFixed(1)).join(",");
    return `M${text(a)} C${text(ab)} ${text(abc)} ${text(mix(abc, bce))}`;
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

  /* A UI's name opens it; without a web page it copies the address. */
  function title(service) {
    if (service.ui !== false) return external(serviceUrl(service), service.name);
    const button = el("button", { type: "button", title: `Copy ${serviceUrl(service)}` }, service.name);
    button.addEventListener("click", () => copy(serviceUrl(service)));
    return button;
  }

  function panel(service) {
    return el(
      "article",
      { className: "panel", "data-id": service.id, "data-state": "checking" },
      el(
        "div",
        { className: "face" },
        el("h3", {}, el("i", { className: "led" }), title(service), el("span", { className: "timing" }, LABELS.checking)),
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

  /* The arrows are mechanical tentacles over the panels: a jointed arm, a lit nerve and a claw. They take no clicks. */
  function wire(data) {
    const main = document.querySelector("main");
    const svg = $("wires");
    let active = null;
    let waiting = 0;
    let arms = [];
    let grabbed = 0; // when the arms of the active service started to reach out
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    // an arm of the active service grows out from it
    const extent = (arm, now) => (arm.near && !still ? Math.min(1, 1 - (1 - Math.min(1, (now - grabbed) / 520)) ** 3) : 1);
    function pose(arm, sway, now) {
      const d = reach(arm.shape(...arm.ends, sway), Math.max(0.04, extent(arm, now)));
      const [tube, plates, nerve] = arm.paths;
      tube.setAttribute("d", d);
      plates.setAttribute("d", armor(d));
      nerve.setAttribute("d", d);
    }
    const node = (id) => document.querySelector(`.panel[data-id="${id}"]`);

    function draw() {
      const origin = main.getBoundingClientRect();
      const box = (id) => {
        const r = node(id).getBoundingClientRect();
        return { left: r.left - origin.left, right: r.right - origin.left, top: r.top - origin.top, bottom: r.bottom - origin.top };
      };
      const shown = shownLinks(data.links, active);
      const layer = (name, d) => {
        const path = document.createElementNS(SVG, "path");
        path.setAttribute("class", name);
        path.setAttribute("d", d);
        return path;
      };
      arms = shown.map((link, i) => {
        const kind = link.kind || "data";
        const down = [link.from, link.to].some((id) => node(id).dataset.state === "down");
        const near = link.from === active || link.to === active;
        // the claw of the active service reaches for the other end; the nerve still runs the way of the data
        const back = link.to === active;
        const ends = back ? [box(link.to), box(link.from)] : [box(link.from), box(link.to)];
        const group = document.createElementNS(SVG, "g");
        group.setAttribute("class", `arm ${kind}${down ? " broken" : ""}${near ? " near" : ""}${back ? " back" : ""}`);
        const paths = ["tube", "armor", "nerve"].map((name) => layer(name, ""));
        paths[2].setAttribute("marker-start", `url(#socket-${down ? "broken" : kind})`);
        paths[2].setAttribute("marker-end", `url(#claw-${down ? "broken" : kind})`);
        group.append(...paths);
        const arm = { group, paths, ends, shape: link.under ? under : curve, phase: i * 1.7, down, near };
        pose(arm, 0, performance.now());
        return arm;
      });
      svg.querySelector(".arms").replaceChildren(...arms.map((arm) => arm.group));
      const related = new Set(active ? shown.filter((l) => l.from === active || l.to === active).flatMap((l) => [l.from, l.to]) : []);
      for (const { id } of data.services) node(id).classList.toggle("faded", Boolean(active) && id !== active && !related.has(id));
    }

    // a short rest, so that crossing a panel on the way elsewhere changes nothing
    const activate = (id, after) => {
      clearTimeout(waiting);
      waiting = setTimeout(() => {
        if (active === id) return;
        active = id;
        grabbed = performance.now();
        draw();
      }, after);
    };
    for (const { id } of data.services) {
      node(id).addEventListener("pointerenter", () => activate(id, 120));
      node(id).addEventListener("pointerleave", () => activate(null, 250));
      node(id).addEventListener("focusin", () => activate(id, 0));
      node(id).addEventListener("focusout", () => activate(null, 250));
    }
    // an arm that lost an end does not writhe
    function writhe(now) {
      for (const arm of arms) {
        if (arm.down && extent(arm, now) >= 1) continue;
        // a slow coil, broken by a short twitch now and then
        const coil = 4 * Math.sin(now / 700 + arm.phase) + 1.5 * Math.sin(now / 260 + arm.phase * 2);
        const twitch = Math.sin(now / 900 + arm.phase * 3) > 0.97 ? 3 * Math.sin(now / 28) : 0;
        pose(arm, arm.down ? 0 : +(coil + twitch).toFixed(1), now);
      }
      requestAnimationFrame(writhe);
    }
    if (!still) requestAnimationFrame(writhe);

    const observer = new ResizeObserver(draw);
    for (const target of [main, ...document.querySelectorAll(".panel")]) observer.observe(target);
    document.fonts.ready.then(draw);
    return draw;
  }

  function endpointCard(endpoint) {
    const address = serviceUrl(endpoint);
    const state = endpoint.probe ? "checking" : "unchecked";
    const button = el("button", { type: "button", className: "copy" }, el("code", {}, address), el("span", {}, "copy"));
    button.addEventListener("click", () => copy(address));
    return el(
      "li",
      { "data-id": endpoint.id, "data-state": state },
      el("h3", {}, el("i", { className: "led" }), endpoint.name, el("span", { className: "timing" }, LABELS[state])),
      el("p", {}, endpoint.text),
      endpoint.hint ? el("p", { className: "role" }, endpoint.hint) : null,
      button,
      varList(endpoint),
      endpoint.probe ? fix(endpoint) : null,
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
    $("ports").append(...data.endpoints.map(endpointCard));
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
      for (const item of items.filter((i) => i.probe)) {
        const ms = byId[item.id] === "up" ? times[probeUrls(item)[0]] : null;
        const node = document.querySelector(`[data-id="${item.id}"]`);
        node.querySelector(".timing").textContent = ms === null ? "offline" : `${ms} ms`;
        const line = node.querySelector("polyline");
        if (!line) continue; // an endpoint has no reply-time line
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
      watch(data, wire(data));
    } catch (error) {
      $("failure").textContent = `The page could not load: ${error.message}`;
      $("failure").hidden = false;
      throw error;
    }
  }

  const api = { serviceUrl, probeUrls, stateOf, states, summary, staged, shownLinks, curve, under, armor, reach, chipName, median, sparkline, fixCommands, docUrl, buildIndex, search, LABELS };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
