/* The plant: a factory site drawn as a calm schematic on a canvas, under the HTML nodes of the
   UIs. The drawing says
   which way the data goes, never how much. A machine that does not answer stops, and so do the lines into it. */
(function (root) {
  "use strict";

  const TONES = { intake: "#8c93b8", process: "#7b9fc7", stream: "#a98d8a", raw: "#8590aa", bronze: "#b08262", silver: "#b4becd",
    gold: "#bda269", query: "#6db8c6", outlet: "#78b598", store: "#9a94ba", farm: "#8c93b8", govern: "#ad87a3", observe: "#b5a075", signin: "#a692a8" };
  const SIZES = { intake: [126, 72], press: [92, 72], hopper: [110, 76], tank: [92, 112], furnace: [124, 88], refinery: [156, 96],
    mixer: [112, 82], outlet: [130, 72], desk: [140, 72], sign: [150, 28], gate: [140, 72], archive: [140, 72], registry: [128, 72], screens: [140, 72],
    radar: [140, 72], flag: [128, 72] };
  const STEEL = "#3a4560";
  const AMBER = "#ffb13d";

  const segment = (a, b) => Math.hypot(b[0] - a[0], b[1] - a[1]);
  const pathLength = (points) => points.slice(1).reduce((sum, q, i) => sum + segment(points[i], q), 0);

  /* Where `s` units along the corner points is: [x, y, angle]. Past the end is the end. */
  function along(points, s) {
    for (let i = 1; i < points.length; i++) {
      const a = points[i - 1], b = points[i], l = segment(a, b);
      if (s <= l || i === points.length - 1) {
        const k = Math.min(1, s / l);
        return [a[0] + (b[0] - a[0]) * k, a[1] + (b[1] - a[1]) * k, Math.atan2(b[1] - a[1], b[0] - a[0])];
      }
      s -= l;
    }
    return [...points[0], 0];
  }

  /* A line runs while neither of its ends is known to be gone. */
  const runs = (link, states) => states[link.from] !== "down" && states[link.to] !== "down";

  /* Where a machine's card opens: above it in the lower part of the plant, and inwards from the side edges. */
  const cardSide = (machine, plant) => ({
    up: machine.y > plant.height * 0.55,
    side: machine.x < plant.width * 0.2 ? "start" : machine.x > plant.width * 0.8 ? "end" : "middle",
  });

  function build(data, host) {
    const canvas = host.querySelector("canvas"), g = canvas.getContext("2d");
    const { width: W, height: H } = data.plant;
    const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
    const machines = [...data.fixtures, ...data.services, ...data.planned.map((p) => ({ ...p, shape: "desk", tone: "govern", planned: true }))];
    const byId = Object.fromEntries(machines.filter((m) => m.id).map((m) => [m.id, m]));
    let states = {};
    let active = null;

    const trace = (p) => { g.beginPath(); p.forEach(([x, y], i) => (i ? g.lineTo(x, y) : g.moveTo(x, y))); };
    const stroke = (colour, width, dash, offset) => { g.strokeStyle = colour; g.lineWidth = width; g.setLineDash(dash || []); g.lineDashOffset = offset || 0; g.stroke(); g.setLineDash([]); };
    const box = (x, y, w, h, r, fill, edge, width = 1.5) => { g.beginPath(); g.roundRect(x, y, w, h, r); if (fill) { g.fillStyle = fill; g.fill(); } if (edge) stroke(edge, width); };
    const dot = (x, y, r, colour) => { g.beginPath(); g.arc(x, y, r, 0, 7); g.fillStyle = colour; g.fill(); };
    const text = (s, x, y, colour, size, align = "center") => { g.font = `500 ${size}px ui-monospace, Menlo, monospace`; g.textAlign = align; g.fillStyle = colour; g.fillText(s, x, y); };
    // a line symbol: corner points relative to (x, y)
    const symbol = (x, y, colour, ...lines) => { for (const points of lines) { trace(points.map(([dx, dy]) => [x + dx, y + dy])); stroke(colour, 1.5); } };

    // the product on a line: raw material, a bronze, silver or gold one, or what is served to users
    function item(x, y, tone) {
      const colour = TONES[tone];
      g.beginPath();
      if (tone === "bronze") { g.moveTo(x - 4.5, y + 3.5); g.lineTo(x, y - 4.5); g.lineTo(x + 4.5, y + 3.5); g.closePath(); }
      else if (tone === "silver") g.rect(x - 3.5, y - 3.5, 7, 7);
      else if (tone === "gold") { g.moveTo(x, y - 5); g.lineTo(x + 5, y); g.lineTo(x, y + 5); g.lineTo(x - 5, y); g.closePath(); }
      else g.arc(x, y, 3.5, 0, 7);
      if (tone === "query" || tone === "outlet") { g.fillStyle = "#090c16"; g.fill(); stroke(colour, 1.6); }
      else { g.fillStyle = colour; g.fill(); }
    }

    // a conduit with two steel walls, its products moving inside
    function line(link, t) {
      const p = link.path, colour = TONES[link.tone], time = runs(link, states) ? t : 0, end = pathLength(p);
      const hot = active === link.from || active === link.to;
      g.lineJoin = "round";
      trace(p); stroke(hot ? colour : STEEL, 12); trace(p); stroke("#090c16", 9.6);
      g.globalAlpha = runs(link, states) ? 0.95 : 0.3;
      for (let s = (time * 28) % 48; s < end; s += 48) { const [x, y] = along(p, s); item(x, y, link.tone); }
      g.globalAlpha = 1;
    }

    function glyph(m, t, colour) {
      const x = m.x, y = m.y - 10;
      if (m.shape === "intake") symbol(x, y, colour, [[-14, -9], [-14, 9], [-4, 9]], [[-14, -9], [-4, -9]], [[-7, 0], [14, 0]], [[8, -6], [14, 0], [8, 6]]);
      else if (m.shape === "press") symbol(x, y, colour, [[0, -12], [0, 5]], [[-6, -1], [0, 5], [6, -1]], [[-13, 11], [13, 11]]);
      else if (m.shape === "hopper") symbol(x, y, colour, [[-16, -11], [16, -11], [4, 2], [4, 12], [-4, 12], [-4, 2], [-16, -11]]);
      else if (m.shape === "furnace") for (const dx of [-14, -2, 10]) symbol(x + dx, y - 3, colour, [[-4, -9], [5, 0], [-4, 9]]);
      else if (m.shape === "refinery") {
        for (const [dx, tall] of [[-22, 34], [-2, 42], [18, 28]]) {
          box(x + dx, y + 16 - tall, 12, tall, 6, null, colour, 1.4);
          for (let dy = 8; dy < tall - 4; dy += 8) symbol(x + dx, y + 16 - tall + dy, STEEL, [[2, 0], [10, 0]]);
        }
      } else if (m.shape === "mixer") {
        g.beginPath(); g.arc(x, y, 16, 0, 7); stroke(colour, 1.4);
        for (let i = 0; i < 3; i++) { const a = t * 0.8 + i * 2.094; symbol(x, y, colour, [[0, 0], [Math.cos(a) * 12, Math.sin(a) * 12]]); }
      } else if (m.shape === "gate") {
        symbol(x, y, colour, [[-18, 11], [-18, -9], [-10, -9], [-10, 11]], [[-10, 0], [18, 0]], [[-22, 11], [20, 11]]);
      } else if (m.shape === "archive") {
        for (const dy of [-9, 0, 9]) symbol(x, y, colour, [[-16, dy + 3], [16, dy + 3]]);
        for (const dx of [-11, -5, 3, 10]) symbol(x + dx, y, colour, [[0, -10], [0, -6]], [[0, -1], [0, 3]], [[0, 8], [0, 12]]);
      } else if (m.shape === "registry") {
        for (const dy of [-12, -3, 6]) { box(x - 16, y + dy, 32, 8, 1, null, colour, 1.2); symbol(x, y + dy, colour, [[-4, 4], [4, 4]]); }
      } else if (m.shape === "radar") {
        symbol(x, y, colour, [[0, 2], [0, 12]], [[-9, 12], [9, 12]]);
        for (const r of [5, 10, 15]) { g.beginPath(); g.arc(x, y + 2, r, Math.PI * 1.15, Math.PI * 1.85); stroke(colour, 1.4); }
      } else if (m.shape === "flag") {
        symbol(x, y, colour, [[-11, -13], [-11, 13]], [[-16, 13], [-6, 13]], [[-11, -12], [13, -12], [7, -5], [13, 2], [-11, 2]]);
      } else if (m.shape === "outlet" || m.shape === "screens") {
        box(x - 22, y - 13, 44, 25, 2, null, colour, 1.4);
        symbol(x, y, colour, [[-16, 6], [-7, -1], [1, 3], [15, -7]]);
      }
    }

    function machine(m, t) {
      const down = states[m.id] === "down", time = down ? 0 : t, [w, h] = SIZES[m.shape];
      const x = m.x - w / 2, y = m.y - h / 2, colour = TONES[m.tone], hot = m.id !== undefined && active === m.id;
      const edge = down ? AMBER : hot ? colour : STEEL;
      if (m.shape === "tank") {
        const top = y + 14, bottom = y + h - 12, level = y + h * 0.44;
        g.beginPath(); g.moveTo(x, top); g.lineTo(x, bottom); g.ellipse(m.x, bottom, w / 2, 10, 0, Math.PI, 0, true); g.lineTo(x + w, top); g.closePath();
        g.fillStyle = "#0e1322"; g.fill(); stroke("#56627f", 1.2);
        g.beginPath(); g.moveTo(x + 6, level); g.lineTo(x + w - 6, level); g.lineTo(x + w - 6, bottom); g.ellipse(m.x, bottom, w / 2 - 6, 6, 0, 0, Math.PI); g.closePath();
        g.fillStyle = colour + "2e"; g.fill(); symbol(m.x, level, colour, [[6 - w / 2, 0], [w / 2 - 6, 0]]);
        g.beginPath(); g.ellipse(m.x, top, w / 2, 10, 0, 0, 7); g.fillStyle = "#171e33"; g.fill(); stroke("#56627f", 1.2);
        text(m.name, m.x, m.y + 14, "#dbe3f5", 15);
        return;
      }
      if (m.shape === "sign") { box(x, y, w, h, 3, "#0b0f1c", down ? AMBER : colour, hot ? 2 : 1); return; }
      const fill = g.createLinearGradient(0, y, 0, y + h); fill.addColorStop(0, "#171e31"); fill.addColorStop(1, "#0d111f");
      g.setLineDash(m.planned ? [5, 4] : []); box(x, y, w, h, 3, m.planned ? "#0a0d17" : fill, edge, hot ? 2 : 1); g.setLineDash([]);
      if (!m.planned) symbol(x, y, colour, [[0.5, 10], [0.5, 0.5], [10, 0.5]]); // corner mark of the area's colour
      glyph(m, time, colour);
      // the name of a UI is an HTML link over the drawing
      if (m.planned) text(m.name, m.x, m.y + 5, "#7c87a8", 15);
      else if (!m.port) text(m.name, m.x, y + h - 9, "#dbe3f5", 14);
    }

    function frame(t) {
      const k = canvas.width / W;
      g.setTransform(k, 0, 0, k, 0, 0); g.clearRect(0, 0, W, H);
      for (let x = 20; x < W; x += 40) for (let y = 20; y < H; y += 40) dot(x, y, 0.9, "rgba(130,150,200,0.2)");
      for (const z of data.zones) {
        const colour = states[z.of] === "down" ? AMBER : TONES[z.tone];
        box(z.x, z.y, z.w, z.h, 4, colour + (z.closed ? "1c" : "08"), colour + (z.closed ? "aa" : "44"), z.closed ? 2 : 1);
        for (const [x, dx] of [[z.x, 1], [z.x + z.w, -1]]) for (const [y, dy] of [[z.y, 1], [z.y + z.h, -1]]) symbol(x, y, colour, [[0, dy * 14], [0, 0], [dx * 14, 0]]);
      }
      // the longest first: where two share a stretch, the one that ends there first shows what rides it
      for (const link of [...data.links].sort((a, b) => pathLength(b.path) - pathLength(a.path))) line(link, t);
      for (const z of data.zones) {
        if (!z.caption) continue;
        g.font = "500 13px ui-monospace, Menlo, monospace";
        const half = g.measureText(z.caption.toUpperCase()).width / 2 + 8;
        box(z.cx - half, z.cy - 11, half * 2, 20, 2, "#070a14");
        text(z.caption.toUpperCase(), z.cx, z.cy + 3, states[z.of] === "down" ? AMBER : TONES[z.tone], 13);
      }
      for (const m of machines) machine(m, t);
      [["raw", "Raw data"], ["bronze", "Bronze"], ["silver", "Silver"], ["gold", "Gold"], ["query", "Served to users"]].forEach(([tone, name], i) => {
        const x = [442, 572, 682, 792, 892][i];
        item(x, 60, tone);
        text(name, x + 14, 64, "#aab4d0", 13, "left");
      });
    }

    const paint = () => frame(still ? 0 : performance.now() / 1000);
    let drawn = 0;
    // at most 60 frames a second, also on a faster screen; a hidden tab gets no frames at all
    function loop(now) { if (now - drawn > 16) { drawn = now; paint(); } requestAnimationFrame(loop); }

    function size() {
      canvas.width = Math.round(canvas.clientWidth * devicePixelRatio);
      canvas.height = Math.round((canvas.width * H) / W);
      paint();
    }

    host.style.setProperty("--ratio", `${W} / ${H}`);
    for (const m of data.services) {
      const node = host.querySelector(`.node[data-id="${m.id}"]`), [w, h] = SIZES[m.shape], side = cardSide(m, data.plant);
      for (const [name, value, of] of [["--x", m.x - w / 2, W], ["--y", m.y - h / 2, H], ["--w", w, W], ["--h", h, H]]) node.style.setProperty(name, `${(100 * value) / of}%`);
      node.classList.add(`card-${side.side}`);
      node.classList.toggle("card-up", side.up);
      const set = (id) => { active = id; if (still) paint(); };
      node.addEventListener("pointerenter", () => set(m.id));
      node.addEventListener("pointerleave", () => set(null));
      node.addEventListener("focusin", () => set(m.id));
      node.addEventListener("focusout", () => set(null));
      node.addEventListener("keydown", (e) => { if (e.key === "Escape") document.activeElement.blur(); });
    }
    new ResizeObserver(size).observe(canvas);
    document.fonts.ready.then(size);
    if (!still) requestAnimationFrame(loop);
    return (next) => { states = next; if (still) paint(); };
  }

  const api = { build, along, pathLength, runs, cardSide };
  if (typeof module !== "undefined") module.exports = api;
  else root.plant = api;
})(this);
