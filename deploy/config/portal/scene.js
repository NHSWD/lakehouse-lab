/* The map: a 2D canvas with a small perspective projection. The nodes are the page's own links (app.js); this file
   places them and draws the core, the rings, the data paths and the pulses. */
(function (root) {
  "use strict";

  // world position of each node (x right, y up, z away from the viewer)
  const LAYOUT = {
    sources: [-500, -10, 40],
    spark: [-310, 0, 30],
    iceberg: [0, 0, 0],
    trino: [215, 5, 10],
    "cube-api": [345, -5, -20],
    superset: [500, 85, 0],
    chat: [480, -95, 20],
    dagster: [-390, 145, -20],
    jupyter: [-165, 165, 40],
    openmetadata: [175, 160, 30],
    keycloak: [215, 0, -270], // on the shield ring
    prometheus: [-300, -125, -20],
    grafana: [-95, -140, -90],
  };
  const COLOURS = {
    analyse: "#5ee7ff",
    build: "#b69cff",
    govern: "#ff8fd0",
    observe: "#7dffb0",
    none: "#e8f7ff",
    down: "#ffb454",
  };
  const RINGS = [
    { colour: "#e0975f", y: -46, radius: 118 }, // bronze
    { colour: "#cfd8ea", y: 0, radius: 100 }, // silver
    { colour: "#ffd66b", y: 46, radius: 82 }, // gold
  ];
  const SHIELD = { rx: 590, rz: 290 };
  const FOCAL = 1500;
  const MAX_PULSES = 48;
  const PER_PATH = 4;
  const BOOT_MS = 1500;

  /* Perspective projection of a world point: yaw around the vertical axis, then pitch (positive looks from above). */
  function project(point, camera, view) {
    const [x, y, z] = point;
    const cy = Math.cos(camera.yaw), sy = Math.sin(camera.yaw);
    const cp = Math.cos(camera.pitch), sp = Math.sin(camera.pitch);
    const x1 = x * cy - z * sy;
    const z1 = x * sy + z * cy;
    const y2 = y * cp + z1 * sp;
    const z2 = z1 * cp - y * sp;
    const scale = FOCAL / (FOCAL + z2);
    return {
      x: view.width / 2 + x1 * scale * view.zoom,
      y: view.height / 2 - y2 * scale * view.zoom,
      scale,
      depth: z2,
    };
  }

  /* Which data paths carry pulses: those whose two ends are both reachable. */
  function livePaths(links, states) {
    return links.filter((l) => states[l.from] === "up" && states[l.to] === "up");
  }

  function pulsesPerPath(paths) {
    return paths ? Math.min(PER_PATH, Math.floor(MAX_PULSES / paths)) : 0;
  }

  const ease = (t) => 1 - Math.pow(1 - Math.min(1, Math.max(0, t)), 3);

  function createScene(canvas, options) {
    const ctx = canvas.getContext("2d");
    const { nodes, links, groups, onPlace, reduced, boot } = options;
    const view = { width: 0, height: 0, zoom: 1 };
    const camera = { yaw: 0, pitch: 0.3 };
    const pointer = { x: 0, y: 0 };
    const states = {};
    const shocks = [];
    const sprites = {};
    const stars = Array.from({ length: 140 }, (_, i) => [
      // a fixed scatter, the same on every load
      ((i * 977) % 1400) - 700,
      ((i * 631) % 620) - 310,
      ((i * 373) % 900) - 200,
    ]);
    let locked = null;
    let frame = 0;
    let last = 0;
    let clock = 0; // ms of drawn animation; stands still while the tab is hidden
    let visible = true;
    const bootFrom = boot && !reduced ? 0 : -BOOT_MS;

    function sprite(colour) {
      if (!sprites[colour]) {
        const c = document.createElement("canvas");
        c.width = c.height = 128;
        const g = c.getContext("2d");
        const fill = g.createRadialGradient(64, 64, 0, 64, 64, 64);
        fill.addColorStop(0, colour);
        fill.addColorStop(0.25, colour + "88");
        fill.addColorStop(1, colour + "00");
        g.fillStyle = fill;
        g.fillRect(0, 0, 128, 128);
        sprites[colour] = c;
      }
      return sprites[colour];
    }

    function glow(p, radius, colour, alpha) {
      ctx.globalAlpha = alpha;
      ctx.drawImage(sprite(colour), p.x - radius, p.y - radius, radius * 2, radius * 2);
      ctx.globalAlpha = 1;
    }

    const at = (point) => project(point, camera, view);
    const hue = (id) => COLOURS[groups[id] || "none"];

    function path(points, colour, alpha, width) {
      ctx.beginPath();
      points.forEach((p, i) => (i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y)));
      ctx.strokeStyle = colour;
      ctx.globalAlpha = alpha;
      ctx.lineWidth = width;
      ctx.stroke();
      ctx.globalAlpha = 1;
    }

    function ring(rx, rz, y, from, sweep, colour, alpha, width) {
      const points = [];
      const steps = Math.max(8, Math.ceil(sweep * 14));
      for (let i = 0; i <= steps; i++) {
        const a = from + (sweep * i) / steps;
        points.push(at([Math.sin(a) * rx, y, Math.cos(a) * rz]));
      }
      path(points, colour, alpha, width);
    }

    // a data path bows upwards between its ends
    function curve(a, b, t) {
      const lift = 34;
      return [0, 1, 2].map((i) => a[i] + (b[i] - a[i]) * t + (i === 1 ? Math.sin(Math.PI * t) * lift : 0));
    }

    function drawCore(built, t) {
      const up = states.iceberg === "up";
      const c = at([0, 0, 0]);
      const pulse = reduced ? 1 : 1 + Math.sin(t / 700) * 0.06;
      glow(c, 190 * view.zoom * built * pulse, up ? "#7aa8ff" : "#3a3560", up ? 0.55 : 0.5);
      glow(c, 62 * view.zoom * built * pulse, up ? "#e8f7ff" : "#8a6a48", up ? 0.95 : 0.6);
      // an octahedron, the iceberg
      const spin = reduced ? 0.6 : t / 2600;
      const equator = [0, 1, 2, 3].map((i) => {
        const a = spin + (i * Math.PI) / 2;
        return at([Math.sin(a) * 44 * built, 0, Math.cos(a) * 44 * built]);
      });
      const top = at([0, 58 * built, 0]), bottom = at([0, -58 * built, 0]);
      const colour = up ? "#e8f7ff" : "#8f86b8";
      equator.forEach((p, i) => path([top, p, bottom, equator[(i + 1) % 4], p], colour, up ? 0.85 : 0.45, 1.2));
    }

    function draw(t) {
      const age = t - bootFrom;
      const core = ease(age / 450);
      const assemble = ease((age - 200) / 900);
      ctx.clearRect(0, 0, view.width, view.height);
      ctx.globalCompositeOperation = "lighter";

      for (const s of stars) {
        const p = at(s);
        ctx.fillStyle = "#aab8ff";
        ctx.globalAlpha = 0.18 * p.scale;
        ctx.fillRect(p.x, p.y, 1.6, 1.6);
      }
      ctx.globalAlpha = 1;

      // the outer shield ring is Keycloak's
      const shield = states.keycloak === "up";
      const turn = reduced ? 0 : t / 9000;
      for (let i = 0; i < 24; i++) {
        const colour = shield ? COLOURS.govern : "#5a5578";
        ring(SHIELD.rx, SHIELD.rz, 0, turn + (i * Math.PI) / 12, 0.19 * assemble, colour, shield ? 0.55 : 0.3, 1.5);
      }
      if (shield) ring(SHIELD.rx + 14, SHIELD.rz + 8, 0, 0, Math.PI * 2 * assemble, COLOURS.govern, 0.14, 6);

      // bronze, silver and gold, stacked
      const lit = states.iceberg === "up";
      RINGS.forEach((r, i) => {
        const spin = (reduced ? 0 : (t / 4000) * (i % 2 ? -1 : 1)) + i * 2;
        const colour = lit ? r.colour : "#5a5578";
        const grow = r.radius * (1.6 - 0.6 * assemble);
        ring(grow, grow, r.y * assemble, spin, Math.PI * 2 * assemble, colour, 0.35, 1);
        ring(grow, grow, r.y * assemble, spin, 1.7 * assemble, colour, 0.95, 3);
      });
      drawCore(core, t);

      const live = new Set(livePaths(links, states));
      const perPath = pulsesPerPath(live.size);
      let n = 0;
      for (const link of links) {
        const a = LAYOUT[link.from], b = LAYOUT[link.to];
        const on = live.has(link);
        const points = [];
        for (let i = 0; i <= 24; i++) points.push(at(curve(a, b, (i / 24) * assemble)));
        const colour = on ? hue(link.to === "iceberg" || link.to === "cube-api" ? link.from : link.to) : "#4b4768";
        path(points, colour, on ? 0.42 : 0.35, on ? 1.4 : 1);
        if (on) path(points, colour, 0.1, 7);
        if (!on || reduced || assemble < 1) continue;
        for (let i = 0; i < perPath; i++) {
          const s = (t / 2600 + i / perPath + n * 0.13) % 1;
          const head = at(curve(a, b, s));
          path([at(curve(a, b, Math.max(0, s - 0.07))), at(curve(a, b, Math.max(0, s - 0.035))), head], colour, 0.9, 2.4);
          glow(head, 11 * head.scale * view.zoom + 3, colour, 0.95);
        }
        n++;
      }

      // every node: lit, dark or still being checked
      const shown = ease((age - 600) / 900);
      for (const node of nodes) {
        if (node === "iceberg") continue;
        const p = at(LAYOUT[node]);
        const state = states[node];
        const r = 16 * p.scale * view.zoom + 5;
        if (state === "up") {
          glow(p, r * 2.6, hue(node), 0.6 * shown);
          glow(p, r * 0.8, "#e8f7ff", shown);
        }
        ctx.beginPath();
        ctx.arc(p.x, p.y, r, 0, Math.PI * 2);
        ctx.strokeStyle = state === "up" ? hue(node) : state === "down" ? COLOURS.down : "#6c6796";
        ctx.globalAlpha = (state === "down" ? 0.65 : 0.9) * shown;
        ctx.lineWidth = 1.4;
        ctx.setLineDash(state === "down" ? [3, 5] : []);
        ctx.stroke();
        ctx.setLineDash([]);
        ctx.globalAlpha = 1;
      }

      // shockwaves of services that came back
      for (let i = shocks.length - 1; i >= 0; i--) {
        const k = (t - shocks[i].start) / 900;
        if (k >= 1) {
          shocks.splice(i, 1);
          continue;
        }
        const p = at(LAYOUT[shocks[i].id]);
        ctx.beginPath();
        ctx.ellipse(p.x, p.y, (10 + 130 * ease(k)) * view.zoom, (10 + 90 * ease(k)) * view.zoom, 0, 0, Math.PI * 2);
        ctx.strokeStyle = hue(shocks[i].id);
        ctx.globalAlpha = (1 - k) * 0.9;
        ctx.lineWidth = 1 + 4 * (1 - k);
        ctx.stroke();
        ctx.globalAlpha = 1;
      }
      ctx.globalCompositeOperation = "source-over";

      for (const node of nodes) onPlace(node, at(LAYOUT[node]));
    }

    // the drift is slow and small, so that a node stays near its place; it stops while one is locked
    function aim(t, dt) {
      if (locked || reduced) return;
      const k = Math.min(1, dt / 280);
      camera.yaw += (Math.sin(t / 9000) * 0.09 + pointer.x * 0.12 - camera.yaw) * k;
      camera.pitch += (0.3 + Math.sin(t / 13000) * 0.04 + pointer.y * 0.09 - camera.pitch) * k;
    }

    function tick(now) {
      frame = requestAnimationFrame(tick);
      const dt = now - last;
      if (dt < 1000 / 60 - 1) return; // at most 60 frames a second
      last = now;
      clock += Math.min(dt, 100);
      aim(clock, Math.min(dt, 100));
      draw(clock);
    }

    // still picture under reduced motion, a loop otherwise; nothing while the tab or the map is out of sight
    function run() {
      cancelAnimationFrame(frame);
      frame = 0;
      if (document.hidden || !visible) return;
      if (reduced) {
        draw(clock);
        return;
      }
      last = performance.now();
      frame = requestAnimationFrame(tick);
    }

    function resize() {
      const box = canvas.getBoundingClientRect();
      const ratio = Math.min(2, window.devicePixelRatio || 1);
      view.width = box.width;
      view.height = box.height;
      view.zoom = Math.min(box.width / 1270, box.height / 480);
      canvas.width = Math.round(box.width * ratio);
      canvas.height = Math.round(box.height * ratio);
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      if (reduced) draw(clock);
    }

    new ResizeObserver(resize).observe(canvas);
    new IntersectionObserver((entries) => {
      visible = entries[entries.length - 1].isIntersecting;
      run();
    }).observe(canvas);
    document.addEventListener("visibilitychange", run);
    canvas.parentElement.addEventListener("pointermove", (e) => {
      const box = canvas.getBoundingClientRect();
      pointer.x = (e.clientX - box.left) / box.width - 0.5;
      pointer.y = (e.clientY - box.top) / box.height - 0.5;
    });
    canvas.parentElement.addEventListener("pointerleave", () => (pointer.x = pointer.y = 0));
    resize();
    run();

    return {
      update(next) {
        for (const id of nodes) {
          if (next[id] === "up" && states[id] === "down" && !reduced) shocks.push({ id, start: clock });
          states[id] = next[id];
        }
        if (reduced) draw(clock);
      },
      lock(id) {
        locked = id;
      },
    };
  }

  const api = { LAYOUT, COLOURS, MAX_PULSES, project, livePaths, pulsesPerPath, createScene };
  if (typeof module !== "undefined") module.exports = api;
  else root.Scene = api;
})(this);
