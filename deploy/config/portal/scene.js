/* The map: a 2D canvas with a small perspective projection. The nodes are the page's own links (app.js); this file
   places them and draws the core, the rings, the data paths and the pulses. */
(function (root) {
  "use strict";

  // One ring per realm of the platform, stacked: governance over everything, observability under it. A ring is wider
  // than it is deep (DEPTH). `label` names the profiles of `make up`.
  const DEPTH = 0.72;
  const REALMS = {
    governance: { label: "governance", y: 190, radius: 250, colour: "#ff8fd0" },
    serve: { label: "bi \u00b7 ai", y: 95, radius: 420, colour: "#5ee7ff" },
    core: { label: "core", y: 0, radius: 270, colour: "#cfd8ea" },
    etl: { label: "etl", y: -80, radius: 410, colour: "#b69cff" },
    obs: { label: "obs", y: -165, radius: 430, colour: "#7dffb0" },
  };
  // where on its ring a service stands: an angle seen from above (0 in front, 90 on the right), null for the middle
  const LAYOUT = {
    keycloak: null, // it signs the users of every ring in
    openmetadata: 125,
    superset: 112,
    chat: 62,
    "seaweedfs-master": null, // the storage holds the data of the platform
    trino: 90,
    spark: 298,
    dagster: 222,
    jupyter: 34,
    prometheus: 350,
    grafana: 312,
  };

  function place(realm, angle) {
    const { y, radius } = REALMS[realm];
    if (angle === null) return [0, y, 0];
    const a = (angle * Math.PI) / 180;
    return [Math.sin(a) * radius, y, -Math.cos(a) * radius * DEPTH];
  }

  const COLOURS = {
    analyse: "#5ee7ff",
    build: "#b69cff",
    govern: "#ff8fd0",
    observe: "#7dffb0",
    none: "#e8f7ff",
    down: "#ffb454",
  };
  const FOCAL = 1100;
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
      x: view.width / 2 + (view.panX || 0) + x1 * scale * view.zoom,
      y: view.height / 2 + (view.lift || 0) + (view.panY || 0) - y2 * scale * view.zoom,
      scale,
      depth: z2,
    };
  }

  /* Which data paths carry pulses: those whose two ends are both reachable. Metadata and control lines never do. */
  function livePaths(links, states) {
    return links.filter((l) => !l.kind && states[l.from] === "up" && states[l.to] === "up");
  }

  function pulsesPerPath(paths) {
    return paths ? Math.min(PER_PATH, Math.floor(MAX_PULSES / paths)) : 0;
  }

  const clamp = (v, low, high) => Math.min(high, Math.max(low, v));

  /* The angle of a ring that shows closest to a screen position: where a dragged service goes. */
  function nearestAngle(realm, screen, camera, view) {
    let best = 0, least = Infinity;
    for (let angle = 0; angle < 360; angle++) {
      const p = project(place(realm, angle), camera, view);
      const far = (p.x - screen.x) ** 2 + (p.y - screen.y) ** 2;
      if (far < least) [best, least] = [angle, far];
    }
    return best;
  }

  const ease = (t) => 1 - Math.pow(1 - Math.min(1, Math.max(0, t)), 3);

  function createScene(canvas, options) {
    const ctx = canvas.getContext("2d");
    const { nodes, links, groups, realms, onPlace, reduced, boot } = options;
    const view = { width: 0, height: 0, zoom: 1, panX: 0, panY: 0 };
    const camera = { yaw: 0, pitch: 0.3 };
    const orbit = { yaw: 0, pitch: 0 }; // what the viewer has turned the scene by
    const angles = {}; // node -> angle on its ring, LAYOUT unless dragged
    const where = {}; // node -> world position
    let grab = null; // screen position of the pointer that drags a node
    const hidden = new Set();
    let magnify = 1;
    let fit = 1;
    let held = false; // a drag is in progress: no drift
    // a service in the middle of its ring stays there
    const settle = (id, angle) => {
      angles[id] = LAYOUT[id] === null ? null : angle ?? LAYOUT[id];
      where[id] = place(realms[id], angles[id]);
    };
    for (const id of nodes) settle(id, options.angles?.[id]);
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

    // the realms as solid rings: a top face and an outer wall per segment, painted far to near
    function slabs(t, built) {
      const faces = [];
      const steps = 64;
      Object.entries(REALMS).forEach(([realm, r], i) => {
        const members = nodes.filter((id) => realms[id] === realm && !hidden.has(id));
        if (!members.length) return;
        const colour = members.some((id) => states[id] === "up") ? r.colour : "#5a5578";
        const outer = r.radius * (1.4 - 0.4 * built), inner = outer - 14, y = r.y * built, deep = 7;
        const spin = (reduced ? 0 : (t / 5000) * (i % 2 ? -1 : 1)) + i * 2;
        const point = (angle, radius, h) => at([Math.sin(angle) * radius, h, Math.cos(angle) * radius * DEPTH]);
        for (let k = 0; k < steps; k++) {
          const a = (k / steps) * Math.PI * 2 * built, b = ((k + 1) / steps) * Math.PI * 2 * built;
          // a bright stretch runs around each ring
          const run = Math.max(0, Math.cos((a + b) / 2 - spin)) ** 8;
          const top = [point(a, outer, y), point(b, outer, y), point(b, inner, y), point(a, inner, y)];
          const wall = [point(a, outer, y), point(b, outer, y), point(b, outer, y - deep), point(a, outer, y - deep)];
          faces.push({ q: wall, colour, alpha: 0.12 + 0.3 * run, edge: 0 });
          faces.push({ q: top, colour, alpha: 0.07 + 0.3 * run, edge: 0.4 + 0.5 * run });
        }
      });
      const depth = (f) => (f.q[0].depth + f.q[1].depth + f.q[2].depth + f.q[3].depth) / 4;
      return faces.map((f) => ({ ...f, depth: depth(f) })).sort((a, b) => b.depth - a.depth);
    }

    function paint(face) {
      ctx.beginPath();
      face.q.forEach((p, i) => (i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y)));
      ctx.closePath();
      ctx.fillStyle = face.colour;
      ctx.globalAlpha = face.alpha;
      ctx.fill();
      ctx.globalAlpha = 1;
      if (face.edge) path(face.q.slice(0, 2), face.colour, face.edge, 1.4);
    }

    function drawCore(built, t) {
      const up = states["seaweedfs-master"] === "up";
      const c = at([0, 0, 0]);
      const pulse = reduced ? 1 : 1 + Math.sin(t / 700) * 0.06;
      glow(c, 190 * view.zoom * built * pulse, up ? "#7aa8ff" : "#3a3560", up ? 0.55 : 0.5);
      glow(c, 62 * view.zoom * built * pulse, up ? "#e8f7ff" : "#8a6a48", up ? 0.95 : 0.6);
      // an octahedron, the iceberg tables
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

      // the rings: the far halves, the core, then the near halves, and their names at the left
      const faces = slabs(t, assemble);
      faces.filter((f) => f.depth > 0).forEach(paint);
      drawCore(core, t);
      faces.filter((f) => f.depth <= 0).forEach(paint);
      ctx.font = `${Math.max(10, 12 * view.zoom)}px ui-monospace, monospace`;
      ctx.textAlign = "right";
      for (const [realm, r] of Object.entries(REALMS)) {
        if (!nodes.some((id) => realms[id] === realm && !hidden.has(id))) continue;
        const p = at([-Math.cos(camera.yaw) * r.radius, r.y, Math.sin(camera.yaw) * r.radius * DEPTH]);
        ctx.fillStyle = r.colour;
        ctx.globalAlpha = 0.9 * assemble;
        ctx.fillText(r.label.toUpperCase(), p.x - 12, p.y + 4);
      }
      ctx.globalAlpha = 1;

      // lines show for the selected service only
      const shownLinks = links.filter((l) => (l.from === locked || l.to === locked) && !hidden.has(l.from) && !hidden.has(l.to));
      const live = new Set(livePaths(shownLinks, states));
      const perPath = pulsesPerPath(live.size);

      // Prometheus measures every pod: a stalk from the service down to the obs ring, and on to Prometheus
      if (locked && !hidden.has("prometheus") && !hidden.has(locked)) {
        const sink = at(where.prometheus);
        for (const node of locked === "prometheus" ? nodes : [locked]) {
          // a service with its own metrics line needs no second one
          if (node === "prometheus" || hidden.has(node) || links.some((l) => l.kind === "metrics" && l.from === node)) continue;
          const [x, , z] = where[node];
          const colour = states.prometheus === "up" && states[node] === "up" ? COLOURS.observe : "#6c6796";
          ctx.setLineDash([2, 6]);
          path([at(where[node]), at([x, REALMS.obs.y, z]), sink], colour, 0.7 * assemble, 1.3);
          ctx.setLineDash([]);
        }
      }
      let n = 0;
      for (const link of shownLinks) {
        const a = where[link.from], b = where[link.to];
        const on = live.has(link);
        const points = [];
        for (let i = 0; i <= 24; i++) points.push(at(curve(a, b, (i / 24) * assemble)));
        if (link.kind) {
          const up = states[link.from] === "up" && states[link.to] === "up";
          // sign-in beams run straight down from Keycloak
          const line = link.kind === "signin" ? [at(a), at(b)] : points;
          const colour = link.kind === "signin" ? COLOURS.govern : link.kind === "metrics" ? COLOURS.observe : hue(link.from);
          ctx.setLineDash(link.kind === "signin" ? [] : [2, 6]);
          path(line, up ? colour : "#6c6796", 0.9, 1.7);
          ctx.setLineDash([]);
          continue;
        }
        const colour = on ? hue(groups[link.to] ? link.to : link.from) : "#4b4768";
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

      // a pink halo marks a UI that Keycloak signs in
      const signed = new Set(hidden.has("keycloak") ? [] : links.filter((l) => l.kind === "signin").map((l) => l.to));

      // every node: lit, dark or still being checked
      const shown = ease((age - 600) / 900);
      for (const node of nodes) {
        if (hidden.has(node)) continue;
        const p = at(where[node]);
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
        if (signed.has(node)) {
          ctx.beginPath();
          ctx.arc(p.x, p.y, r + 5, 0, Math.PI * 2);
          ctx.strokeStyle = COLOURS.govern;
          ctx.globalAlpha = 0.75 * shown;
          ctx.lineWidth = 2;
          ctx.stroke();
        }
        ctx.globalAlpha = 1;
      }

      // shockwaves of services that came back
      for (let i = shocks.length - 1; i >= 0; i--) {
        const k = (t - shocks[i].start) / 900;
        if (k >= 1) {
          shocks.splice(i, 1);
          continue;
        }
        if (hidden.has(shocks[i].id)) continue;
        const p = at(where[shocks[i].id]);
        ctx.beginPath();
        ctx.ellipse(p.x, p.y, (10 + 130 * ease(k)) * view.zoom, (10 + 90 * ease(k)) * view.zoom, 0, 0, Math.PI * 2);
        ctx.strokeStyle = hue(shocks[i].id);
        ctx.globalAlpha = (1 - k) * 0.9;
        ctx.lineWidth = 1 + 4 * (1 - k);
        ctx.stroke();
        ctx.globalAlpha = 1;
      }
      ctx.globalCompositeOperation = "source-over";

      for (const node of nodes) onPlace(node, at(where[node]));
    }

    // the drift is slow and small, so that a node stays near its place; it stops while one is locked or held
    function aim(t, dt) {
      if (locked || held || reduced) return;
      const k = Math.min(1, dt / 280);
      camera.yaw += (orbit.yaw + Math.sin(t / 7000) * 0.3 + pointer.x * 0.1 - camera.yaw) * k;
      camera.pitch += (0.3 + orbit.pitch + Math.sin(t / 13000) * 0.03 + pointer.y * 0.06 - camera.pitch) * k;
    }

    // with the loop stopped (reduced motion) a change has to be drawn by itself
    const redraw = () => reduced && draw(clock);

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
      fit = Math.min(box.width / 1270, box.height / 690);
      view.zoom = fit * magnify;
      view.lift = -48 * fit; // the nodes in front reach lower than those behind reach up
      canvas.width = Math.round(box.width * ratio);
      canvas.height = Math.round(box.height * ratio);
      ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
      redraw();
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
        redraw();
      },
      lock(id) {
        locked = id;
        redraw();
      },
      hide(ids) {
        hidden.clear();
        ids.forEach((id) => hidden.add(id));
        redraw();
      },
      // a node follows the pointer along its ring
      drag(id, dx, dy) {
        held = true;
        if (angles[id] === null) return;
        grab = grab || at(where[id]);
        grab = { x: grab.x + dx, y: grab.y + dy };
        settle(id, nearestAngle(realms[id], grab, camera, view));
        draw(clock);
      },
      turn(dx, dy) {
        held = true;
        orbit.yaw = clamp(orbit.yaw + dx / 300, -1.2, 1.2);
        orbit.pitch = clamp(orbit.pitch + dy / 300, -0.25, 0.8);
        camera.yaw = orbit.yaw;
        camera.pitch = 0.3 + orbit.pitch;
        draw(clock);
      },
      pan(dx, dy) {
        view.panX += dx;
        view.panY += dy;
        draw(clock);
      },
      release() {
        held = false;
        grab = null;
      },
      zoom(factor) {
        magnify = clamp(magnify * factor, 0.5, 3);
        view.zoom = fit * magnify;
        draw(clock);
      },
      reset() {
        magnify = 1;
        view.zoom = fit;
        view.panX = view.panY = orbit.yaw = orbit.pitch = camera.yaw = 0;
        camera.pitch = 0.3;
        for (const id of nodes) settle(id);
        draw(clock);
      },
      angles: () => Object.fromEntries(nodes.filter((id) => angles[id] !== LAYOUT[id]).map((id) => [id, angles[id]])),
    };
  }

  const api = { LAYOUT, REALMS, COLOURS, place, MAX_PULSES, project, livePaths, pulsesPerPath, nearestAngle, createScene };
  if (typeof module !== "undefined") module.exports = api;
  else root.Scene = api;
})(this);
