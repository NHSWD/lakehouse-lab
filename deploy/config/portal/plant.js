/* The plant: conveyor belts, pipes, tanks and machines on a canvas, under the HTML nodes of the UIs. The drawing says
   which way the data goes, never how much. A machine that does not answer stops, and so do the lines into it. */
(function (root) {
  "use strict";

  const TONES = { intake: "#9d8cff", process: "#6ea8ff", stream: "#ff8d6e", raw: "#7a86b8", bronze: "#e0915a", silver: "#c9d6ea",
    gold: "#ffcd4d", query: "#46e6f0", outlet: "#5dffa0", store: "#b58cff", farm: "#9d8cff", govern: "#ff5fc4", observe: "#ffcd4d", signin: "#ff9fd8" };
  const WIRES = { meta: "#8fb4ff", metrics: "#ffd25f", signin: "#ff5fc4" };
  const SIZES = { intake: [108, 72], press: [92, 72], hopper: [110, 76], tank: [92, 112], furnace: [124, 88], refinery: [156, 96],
    mixer: [112, 82], outlet: [130, 72], tower: [150, 66], desk: [140, 54], sign: [230, 28] };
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

  /* The wires to draw: those marked `always`, and those of the pointed or focused machine. */
  const shownWires = (links, active) => links.filter((l) => !l.path && (l.always || l.from === active || l.to === active));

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
    const text = (s, x, y, colour, size) => { g.font = `600 ${size}px ui-monospace, Menlo, monospace`; g.textAlign = "center"; g.fillStyle = colour; g.fillText(s, x, y); };
    function gear(x, y, r, angle, colour) {
      g.beginPath();
      for (let i = 0; i < 32; i++) { const a = angle + (i / 32) * Math.PI * 2, rr = i % 4 < 2 ? r : r * 0.74; g.lineTo(x + Math.cos(a) * rr, y + Math.sin(a) * rr); }
      g.closePath(); g.fillStyle = "#232a48"; g.fill(); stroke(colour, 1.2); dot(x, y, r * 0.28, "#05060d");
    }

    function line(link, t) {
      const p = link.path, colour = TONES[link.tone], time = runs(link, states) ? t : 0, end = pathLength(p);
      g.lineJoin = "round";
      if (active === link.from || active === link.to) { trace(p); g.globalAlpha = 0.3; stroke(colour, 36); g.globalAlpha = 1; }
      if (link.kind === "belt") {
        trace(p); stroke("#000a", 30); trace(p); stroke("#3b4367", 26); trace(p); stroke("#12162a", 20); trace(p); stroke("#2a3152", 20, [3, 9], -time * 40);
        for (let s = (time * 40) % 46; s < end; s += 46) {
          const [x, y, a] = along(p, s);
          g.save(); g.translate(x, y); g.rotate(a); box(-6, -6, 12, 12, 2, colour, "#05060d"); g.fillStyle = "#05060d88"; g.fillRect(-6, -1, 12, 2); g.restore();
        }
      } else {
        trace(p); stroke("#000a", 22); trace(p); stroke("#5c678f", 17); trace(p); stroke("#171c33", 11); trace(p); stroke(colour, 6, [14, 12], -time * 55);
        for (let s = 40; s < end - 30; s += 80) { const [x, y, a] = along(p, s); g.save(); g.translate(x, y); g.rotate(a); box(-3, -11, 6, 22, 1, "#48527a", "#0a0c18", 1); g.restore(); }
      }
    }

    function wire(link, t) {
      const p = byId[link.from], q = byId[link.to], near = active === link.from || active === link.to;
      // between two machines of one row the wire arches over those in between
      const level = Math.abs(p.y - q.y) < 40, middle = level ? p.y - 70 : (p.y + q.y) / 2;
      g.beginPath(); g.moveTo(p.x, p.y); g.bezierCurveTo(p.x, middle, q.x, middle, q.x, q.y);
      g.globalAlpha = near ? 1 : 0.4; stroke(WIRES[link.kind], near ? 2.5 : 1.3, [3, 7], -t * 20); g.globalAlpha = 1;
    }

    // a robot arm that swings items from a line into its machine
    function arm([x, y], t, running, colour, phase) {
      const swing = running ? Math.sin(t * 2.2 + phase) : 0, a = -Math.PI / 2 + swing * 1.1, b = a + swing * 0.9;
      const ex = x + Math.cos(a) * 15, ey = y + Math.sin(a) * 15, hx = ex + Math.cos(b) * 14, hy = ey + Math.sin(b) * 14;
      g.beginPath(); g.moveTo(x, y); g.lineTo(ex, ey); g.lineTo(hx, hy); stroke("#05060d", 7); stroke("#97a3cc", 4);
      for (const side of [-1, 1]) {
        g.beginPath(); g.moveTo(hx, hy); g.lineTo(hx + Math.cos(b + side * 0.8) * 7, hy + Math.sin(b + side * 0.8) * 7);
        g.lineTo(hx + Math.cos(b + side * 0.15) * 11, hy + Math.sin(b + side * 0.15) * 11); stroke("#d3dcf7", 2);
      }
      dot(x, y, 5, "#232a48"); stroke(colour, 1.5); dot(ex, ey, 2.5, "#ff3355");
    }

    function machine(m, t) {
      const down = states[m.id] === "down", time = down ? 0 : t, [w, h] = SIZES[m.shape];
      const x = m.x - w / 2, y = m.y - h / 2, colour = TONES[m.tone], hot = m.id !== undefined && active === m.id, cy = m.y - 9;
      if (m.shape === "tank") {
        box(x + 6, y + 10, w, h, 16, "#0008"); box(x, y, w, h, 16, "#151a30", "#65709c");
        g.save(); g.beginPath(); g.roundRect(x + 7, y + 20, w - 14, h - 28, 9); g.clip();
        g.fillStyle = colour + "55"; g.beginPath(); g.moveTo(x, y + h);
        for (let i = 0; i <= w; i += 4) g.lineTo(x + i, y + h * 0.42 + Math.sin(i / 11 + time * 2 + m.x) * 3);
        g.lineTo(x + w, y + h); g.fill(); g.restore();
        g.beginPath(); g.ellipse(m.x, y + 14, w / 2 - 5, 10, 0, 0, 7); g.fillStyle = "#2a3153"; g.fill(); stroke("#7a86b8", 1.2);
        text(m.name, m.x, m.y + 8, "#fff", 16);
        return;
      }
      const edge = down ? AMBER : colour;
      if (m.shape === "sign") { box(x, y, w, h, 6, "#0d1020", edge, hot ? 2.5 : 1); return; }
      box(x + 7, y + 10, w, h, 8, "#0009"); box(x, y + 7, w, h, 8, "#0d1020"); box(x, y, w, h, 8, m.planned ? "#0b0d18" : "#1b2140");
      g.setLineDash(m.planned ? [5, 4] : []); g.shadowColor = edge; g.shadowBlur = hot ? 22 : 0; box(x, y, w, h, 8, null, edge, hot ? 2.5 : 1.3); g.shadowBlur = 0; g.setLineDash([]);
      for (const bx of [x + 6, x + w - 6]) for (const by of [y + 6, y + h - 6]) dot(bx, by, 1.8, "#8f9bc4");
      if (m.shape === "intake") {
        box(m.x - 26, cy - 16, 52, 26, 4, "#05060d", "#59638f");
        for (let i = 0; i < 4; i++) { g.fillStyle = colour; g.globalAlpha = 0.3 + 0.7 * ((time * 1.6 + i * 0.25) % 1); g.fillRect(m.x - 21 + i * 11, cy - 10, 8, 14); }
        g.globalAlpha = 1;
      } else if (m.shape === "refinery") {
        for (const [dx, tall] of [[-48, 44], [-26, 58], [42, 50]]) {
          box(m.x + dx - 8, m.y - tall - 18, 16, tall, 7, "#2b3358", "#8f9bc4", 1);
          for (let i = 0; i < 3 && !down; i++) { const k = (time * 0.5 + i / 3 + (dx + 100) / 100) % 1; dot(m.x + dx + Math.sin(k * 6) * 4, m.y - tall - 22 - k * 30, 3 + k * 6, `rgba(150,230,255,${0.28 * (1 - k)})`); }
        }
        gear(m.x - 8, cy, 19, time * 1.4, colour); gear(m.x + 22, cy + 8, 13, -time * 2.1, colour);
      } else if (m.shape === "furnace") {
        const glow = down ? 0.15 : 0.55 + 0.45 * Math.sin(time * 7);
        box(m.x - 34, cy - 20, 38, 34, 6, `rgba(255,${120 + glow * 80},60,${0.25 + glow * 0.55})`, "#8f9bc4", 1.2); gear(m.x + 30, cy - 3, 17, time * 2.6, colour);
      } else if (m.shape === "press") {
        const drop = Math.abs(Math.sin(time * 3)) * 12;
        box(m.x - 6, y + 8, 12, 10 + drop, 2, "#3b4367"); box(m.x - 22, y + 16 + drop, 44, 9, 2, "#8f9bc4");
      } else if (m.shape === "hopper") {
        g.beginPath(); g.moveTo(m.x - 30, cy - 18); g.lineTo(m.x + 30, cy - 18); g.lineTo(m.x + 10, cy + 14); g.lineTo(m.x - 10, cy + 14); g.closePath(); g.fillStyle = "#2b3358"; g.fill(); stroke(colour, 1.5);
        g.fillStyle = colour;
        for (let i = 0; i < 9; i++) g.fillRect(m.x - 22 + (i % 5) * 10 + (i > 4 ? 5 : 0), cy - 14 + (i > 4 ? 9 : 0) + Math.sin(time * 4 + i) * 1.5, 6, 6);
      } else if (m.shape === "mixer") {
        dot(m.x, cy, 22, "#05060d"); stroke("#8f9bc4", 1.5);
        for (let i = 0; i < 3; i++) { const a = time * 3 + i * 2.094; g.beginPath(); g.moveTo(m.x, cy); g.quadraticCurveTo(m.x + Math.cos(a) * 16, cy + Math.sin(a) * 16, m.x + Math.cos(a + 0.6) * 18, cy + Math.sin(a + 0.6) * 18); stroke(colour, 4); }
      } else if (m.shape === "outlet") {
        box(m.x - 34, y + 9, 68, 32, 3, "#05060d", "#59638f");
        g.fillStyle = colour + "bb";
        for (let i = 0; i < 8; i++) { const tall = 6 + ((i * 7) % 19); g.fillRect(m.x - 29 + i * 7.6, y + 37 - tall, 5, tall); }
      }
      // the name of a UI is an HTML link over the drawing
      if (m.planned) text(m.name, m.x, m.y + 5, "#8d98bd", 15);
      else if (!m.url && !m.port) text(m.name, m.x, y + h - 8, "#fff", 14);
    }

    function frame(t) {
      const k = canvas.width / W;
      g.setTransform(k, 0, 0, k, 0, 0); g.clearRect(0, 0, W, H);
      for (let x = 0; x <= W; x += 40) { g.beginPath(); g.moveTo(x, 0); g.lineTo(x, H); stroke("rgba(90,110,190,0.12)", 1); }
      for (let y = 0; y <= H; y += 40) { g.beginPath(); g.moveTo(0, y); g.lineTo(W, y); stroke("rgba(90,110,190,0.12)", 1); }
      for (const z of data.zones) {
        const colour = TONES[z.tone];
        if (z.name) { if (z.h > 60) box(z.x, z.y, z.w, z.h, 12, colour + "0d", colour + "44"); text(z.name.toUpperCase(), z.x + z.w / 2, z.y + (z.h > 60 ? 26 : 33), colour, 15); }
        else box(z.x, z.y, z.w, z.h, 14, colour + "10", colour + "55");
        if (z.tone === "farm") {
          g.save(); g.beginPath(); g.rect(z.x, z.y + z.h - 8, z.w, 8); g.clip();
          for (let x = z.x; x < z.x + z.w; x += 20) { g.beginPath(); g.moveTo(x, z.y + z.h); g.lineTo(x + 10, z.y + z.h - 8); stroke("#ffcd4d88", 5); }
          g.restore();
        }
      }
      for (const link of shownWires(data.links, active)) wire(link, t);
      for (const link of data.links) if (link.path) line(link, t);
      for (const m of machines) machine(m, t);
      machines.filter((m) => m.arm).forEach((m, i) => arm(m.arm, t, states[m.id] !== "down", TONES[m.tone], i * 2));
    }

    const paint = () => frame(still ? 0 : performance.now() / 1000);
    function loop() { paint(); requestAnimationFrame(loop); }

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

  const api = { build, along, pathLength, shownWires, runs, cardSide };
  if (typeof module !== "undefined") module.exports = api;
  else root.plant = api;
})(this);
