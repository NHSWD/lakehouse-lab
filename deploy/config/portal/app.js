/* The overview page: catalogue (services.json), reachability checks, cards, map nodes and command bar. */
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

  function grouped(data) {
    return data.groups.map((g) => ({ ...g, services: data.services.filter((s) => s.group === g.id) }));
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

  /* The map nodes a category filter takes away. */
  function hiddenIds(entries, off) {
    return entries.filter((e) => off.includes(e.group)).map((e) => e.id);
  }

  function ago(ms) {
    const s = Math.max(0, Math.round(ms / 1000));
    return s < 1 ? "just now" : `${s} s ago`;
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

  const linkList = (item) =>
    item.links && item.links.length
      ? el("ul", { className: "links" }, ...item.links.map((l) => el("li", {}, external(serviceUrl(item, l.path), l.name))))
      : null;

  function card(service) {
    const title = external(serviceUrl(service), service.name);
    return el(
      "article",
      { className: "card", "data-id": service.id, "data-state": "checking" },
      el("h3", {}, title, el("span", { className: "port" }, `:${service.port}`)),
      el("p", {}, service.text),
      el("p", { className: "hint" }, service.hint),
      varList(service),
      linkList(service),
      service.command ? copyButton(service.command) : null,
      el("div", { className: "status" }, el("span", { className: "badge" }, LABELS.checking), el("span", { className: "timing" })),
      fix(service),
    );
  }

  function row(endpoint) {
    const address = serviceUrl(endpoint);
    const state = endpoint.probe ? "checking" : "unchecked";
    const button = el("button", { type: "button", className: "copy" }, el("code", {}, address), el("span", {}, "copy"));
    button.addEventListener("click", () => copy(address));
    return el(
      "tr",
      { "data-id": endpoint.id, "data-state": state },
      el("td", {}, endpoint.name),
      el("td", {}, button),
      el("td", {}, endpoint.text),
      el("td", {}, varList(endpoint) || endpoint.hint || "none"),
      el("td", {}, el("span", { className: "badge" }, LABELS[state]), el("div", { className: "timing mono" }), endpoint.probe ? fix(endpoint) : null),
    );
  }

  function render(data) {
    $("services").append(
      ...grouped(data).map((g) =>
        el("section", { className: "group", "data-group": g.id }, el("h2", {}, g.name), el("div", { className: "cards" }, ...g.services.map(card))),
      ),
    );
    $("endpoints").append(...data.endpoints.map(row));
    $("docs").append(...data.docs.map((d) => el("li", {}, external(docUrl(data, d), d.name))));
    $("demos").append(...data.demos.map((d) => el("li", {}, copyButton(d.command, d.text))));
    // the edge light of a card follows the pointer
    $("services").addEventListener("pointermove", (e) => {
      const target = e.target.closest(".card");
      if (!target) return;
      const box = target.getBoundingClientRect();
      target.style.setProperty("--mx", `${e.clientX - box.left}px`);
      target.style.setProperty("--my", `${e.clientY - box.top}px`);
    });
  }

  /* ---- the map: real links over the canvas, and the panel of the locked one ---- */

  // the map shows the web UIs only
  function mapEntries(data) {
    return data.services.map((s) => ({ ...s, href: serviceUrl(s) }));
  }

  function buildMap(data) {
    const holo = $("holo");
    const reticle = $("reticle");
    const elements = new Map();
    const positions = new Map();
    const entries = mapEntries(data);
    let locked = null;
    let closing = 0;
    let scene = null;

    function place() {
      if (!locked) return;
      const p = positions.get(locked.id);
      const deck = $("deck").getBoundingClientRect();
      reticle.style.transform = `translate(${p.x}px, ${p.y}px)`;
      const width = holo.offsetWidth, height = holo.offsetHeight;
      // outwards, since the lines mostly run towards the middle; inwards when there is no room
      const right = p.x + 44, left = p.x - 44 - width;
      const outwards = p.x > deck.width / 2 ? right : left;
      const x = outwards >= 8 && outwards + width <= deck.width - 8 ? outwards : outwards === right ? left : right;
      const y = Math.min(Math.max(8, p.y - height / 2), deck.height - height - 8);
      holo.style.transform = `translate(${Math.max(8, x)}px, ${y}px)`;
      holo.style.left = holo.style.top = "0";
    }

    function open(entry) {
      clearTimeout(closing);
      if (locked === entry) return;
      locked = entry;
      const node = elements.get(entry.id);
      const state = node.dataset.state;
      holo.replaceChildren(
        el("h3", {}, entry.name),
        state ? el("span", { className: "badge" }, LABELS[state]) : "",
        el("p", {}, entry.text),
        ...[
          entry.hint && el("p", { className: "hint" }, entry.hint),
          varList(entry),
          linkList(entry),
          state === "down" && entry.profiles && fix(entry),
        ].filter(Boolean),
      );
      holo.dataset.state = reticle.dataset.state = state || "";
      holo.dataset.group = reticle.dataset.group = entry.group || "";
      node.after(holo); // so that Tab goes from the node into its panel
      holo.hidden = reticle.hidden = false;
      scene.lock(entry.id);
      place();
    }

    function close() {
      clearTimeout(closing);
      locked = null;
      holo.hidden = reticle.hidden = true;
      scene.lock(null);
    }

    const closeSoon = () => {
      clearTimeout(closing);
      closing = setTimeout(() => {
        // the keyboard keeps it open: focus on its node or inside it
        const focused = document.activeElement;
        if (locked && focused !== elements.get(locked.id) && !holo.contains(focused)) close();
      }, 260);
    };

    for (const entry of entries) {
      const state = el("span", { className: "state" }, LABELS.checking);
      const label = el("span", { className: "label" }, el("span", { className: "name" }, entry.name), state);
      const node = external(entry.href, label, { className: "node" });
      node.dataset.id = entry.id;
      if (entry.group) node.dataset.group = entry.group;
      node.addEventListener("pointerenter", () => $("deck").classList.contains("dragging") || open(entry));
      node.addEventListener("pointerleave", closeSoon);
      node.addEventListener("focus", () => open(entry));
      elements.set(entry.id, node);
      $("nodes").append(node);
    }
    holo.addEventListener("pointerenter", () => clearTimeout(closing));
    holo.addEventListener("pointerleave", closeSoon);
    $("nodes").addEventListener("focusout", (e) => {
      if (!$("nodes").contains(e.relatedTarget)) closeSoon();
    });
    document.addEventListener("keydown", (e) => {
      if (e.key === "Escape" && locked) close();
    });

    // what the viewer arranged, kept in this browser only
    let saved = {};
    try {
      saved = JSON.parse(localStorage.getItem("portal.map.4")) || {};
    } catch {
      // storage is blocked or holds something else: the default arrangement
    }
    const off = Array.isArray(saved.off) ? [...saved.off] : [];
    const known = Object.entries(saved.angles || {}).filter(([, angle]) => Number.isFinite(angle));

    const reduced = window.matchMedia("(prefers-reduced-motion: reduce)");
    let boot = true;
    try {
      boot = !sessionStorage.getItem("booted");
      sessionStorage.setItem("booted", "1");
    } catch {
      // storage is blocked: boot every time
    }
    scene = root.Scene.createScene($("map"), {
      nodes: entries.map((e) => e.id),
      realms: Object.fromEntries(entries.map((e) => [e.id, e.realm])),
      links: data.links,
      groups: Object.fromEntries(entries.map((e) => [e.id, e.group])),
      reduced: reduced.matches,
      angles: Object.fromEntries(known),
      boot,
      onPlace(id, p) {
        positions.set(id, p);
        const node = elements.get(id);
        node.style.transform = `translate(${p.x}px, ${p.y}px)`;
        // nearer nodes lie over farther ones, with a larger name
        node.style.zIndex = Math.max(1, Math.min(99, Math.round(50 - p.depth / 10)));
        node.style.setProperty("--near", Math.max(0.85, Math.min(1.25, p.scale)).toFixed(2));
        if (locked && locked.id === id) place();
      },
    });
    reduced.addEventListener("change", () => location.reload());

    const keep = () => {
      try {
        localStorage.setItem("portal.map.4", JSON.stringify({ off, angles: scene.angles() }));
      } catch {
        // storage is blocked: the arrangement lasts until the page is left
      }
    };

    function filter() {
      const gone = new Set(hiddenIds(entries, off));
      for (const [id, node] of elements) node.hidden = gone.has(id);
      scene.hide([...gone]);
      for (const section of $("services").children) section.hidden = off.includes(section.dataset.group);
      if (locked && gone.has(locked.id)) close();
    }

    for (const g of data.groups) {
      const button = el("button", { type: "button", "data-group": g.id, "aria-pressed": String(!off.includes(g.id)) }, g.name);
      button.addEventListener("click", () => {
        const was = off.indexOf(g.id);
        if (was < 0) off.push(g.id);
        else off.splice(was, 1);
        button.setAttribute("aria-pressed", String(was >= 0));
        filter();
        keep();
      });
      $("legend").append(el("li", {}, button));
    }
    filter();

    $("zoom-in").addEventListener("click", () => scene.zoom(1.25));
    $("zoom-out").addEventListener("click", () => scene.zoom(0.8));
    $("reset").addEventListener("click", () => {
      scene.reset();
      keep();
    });

    // drag a node along its ring, the background to turn the scene, with Shift to slide it
    const deck = $("deck");
    let drag = null;
    let dragged = false;
    deck.addEventListener("pointerdown", (e) => {
      if (e.button !== 0 || e.pointerType === "touch" || e.target.closest("#holo")) return;
      drag = { id: e.target.closest(".node")?.dataset.id, x: e.clientX, y: e.clientY, far: 0 };
      dragged = false;
    });
    window.addEventListener("pointermove", (e) => {
      if (!drag) return;
      const dx = e.clientX - drag.x, dy = e.clientY - drag.y;
      drag.far += Math.abs(dx) + Math.abs(dy);
      if (drag.far < 5) return; // still a click
      drag.x = e.clientX;
      drag.y = e.clientY;
      dragged = true;
      if (locked) close();
      deck.classList.add("dragging");
      if (drag.id) scene.drag(drag.id, dx, dy);
      else if (e.shiftKey) scene.pan(dx, dy);
      else scene.turn(dx, dy);
    });
    const drop = () => {
      if (!drag) return;
      drag = null;
      deck.classList.remove("dragging");
      scene.release();
      if (dragged) keep();
    };
    window.addEventListener("pointerup", drop);
    window.addEventListener("pointercancel", drop);
    // the click that ends a drag opens nothing
    deck.addEventListener("click", (e) => {
      if (dragged && e.target.closest(".node")) e.preventDefault();
      dragged = false;
    }, true);
    deck.addEventListener("dragstart", (e) => e.preventDefault());
    // pinch, or the wheel with Ctrl or Cmd; a plain wheel still scrolls the page
    deck.addEventListener("wheel", (e) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      scene.zoom(Math.exp(-e.deltaY / 200));
    }, { passive: false });

    return {
      update(byId) {
        for (const [id, node] of elements) {
          node.dataset.state = byId[id];
          node.querySelector(".state").textContent = LABELS[byId[id]];
        }
        scene.update(byId);
      },
    };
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

  function watch(data, onChange) {
    const results = {};
    const times = {}; // URL -> {ms, at}
    const items = [...data.services, ...data.endpoints];
    const urls = [...new Set(items.flatMap(probeUrls))];
    let running = false;

    function tick() {
      let latest = null;
      for (const item of items.filter((i) => i.probe)) {
        const t = times[probeUrls(item)[0]];
        if (!t) continue;
        if (!latest || t.at > latest.at) latest = t;
        const text = `${t.ms === null ? "no answer" : `${t.ms} ms`} · ${ago(Date.now() - t.at)}`;
        for (const node of document.querySelectorAll(`.card[data-id="${item.id}"] .timing, tr[data-id="${item.id}"] .timing`)) {
          node.textContent = text;
        }
      }
      if (latest) $("age").textContent = ago(Date.now() - latest.at);
    }

    function apply() {
      const byId = states(data, results);
      for (const node of document.querySelectorAll(".card[data-id], tr[data-id]")) {
        const state = byId[node.dataset.id];
        node.dataset.state = state;
        node.querySelector(".badge").textContent = LABELS[state];
      }
      const { up, total } = summary(data, byId);
      $("count").textContent = `${up} of ${total}`;
      onChange(byId);
      tick();
    }

    async function round() {
      if (running || document.hidden) return;
      running = true;
      const done = await Promise.all(
        urls.map(async (url) => {
          const r = await probe(url);
          results[url] = r.ok;
          times[url] = { ms: r.ms, at: Date.now() };
          apply(); // each service lights up as its own check returns
          return r;
        }),
      );
      const answered = done.filter((r) => r.ok).map((r) => r.ms).sort((a, b) => a - b);
      $("rtt").textContent = answered.length ? `${answered[answered.length >> 1]} ms median` : "no answer";
      running = false;
    }

    setInterval(round, EVERY_MS);
    setInterval(tick, 1000);
    document.addEventListener("visibilitychange", round);
    round();
  }

  async function main() {
    try {
      const response = await fetch("services.json");
      if (!response.ok) throw new Error(`services.json: HTTP ${response.status}`);
      const data = await response.json();
      render(data);
      const map = buildMap(data);
      buildBar(data);
      watch(data, map.update);
    } catch (error) {
      $("failure").textContent = `The page could not load: ${error.message}`;
      $("failure").hidden = false;
      throw error;
    }
  }

  const api = { serviceUrl, probeUrls, stateOf, states, summary, grouped, fixCommands, docUrl, buildIndex, search, hiddenIds, ago, LABELS };
  if (typeof module !== "undefined") module.exports = api;
  else main();
})(this);
