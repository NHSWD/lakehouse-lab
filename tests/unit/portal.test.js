// The overview page (#430): URL building, grouping, states, command bar matching, reply-time lines and the plant.
const test = require("node:test");
const assert = require("node:assert/strict");
const app = require("../../deploy/config/portal/app.js");
const plant = require("../../deploy/config/portal/plant.js");

// the ports are arbitrary: the page takes them from services.json
const service = (id, extra = {}) => ({ id, name: id, port: 100, probe: "/ok", text: "", profiles: ["etl"], ...extra });
const data = {
  repo: "https://example.test/repo",
  services: [
    service("spark"),
    service("dagster", { port: 101, needs: [{ port: 102, probe: "/info" }], links: [{ name: "Runs", path: "/runs" }] }),
    service("superset", { port: 103, profiles: ["bi"] }),
  ],
  endpoints: [
    { id: "s3", name: "S3", port: 104, probe: "/", text: "storage", profiles: ["core"] },
    { id: "postgres", name: "Postgres", port: 105, scheme: "postgresql", text: "databases", profiles: ["core"] },
  ],
  docs: [{ name: "Architecture", path: "docs/architecture.md" }],
  demos: [{ command: "make demo-m2", text: "ingestion" }],
};
const [spark, dagster] = data.services;
const up = (...items) => Object.fromEntries(items.flatMap(app.probeUrls).map((u) => [u, true]));

test("URLs use localhost, the port of the catalogue and the scheme", () => {
  assert.equal(app.serviceUrl(spark), "http://localhost:100");
  assert.equal(app.serviceUrl(dagster, "/runs"), "http://localhost:101/runs");
  assert.equal(app.serviceUrl({ port: 9, scheme: "https", path: "/ui/" }), "https://localhost:9/ui/");
  assert.equal(app.docUrl(data, data.docs[0]), "https://example.test/repo/blob/main/docs/architecture.md");
  assert.deepEqual(app.probeUrls(dagster), ["http://localhost:101/ok", "http://localhost:102/info"]);
  assert.deepEqual(app.probeUrls(data.endpoints[1]), []);
});

test("checking, reachable, not reachable and not checked", () => {
  assert.equal(app.stateOf(spark, {}), "checking");
  assert.equal(app.stateOf(spark, up(spark)), "up");
  assert.equal(app.stateOf(spark, { [app.probeUrls(spark)[0]]: false }), "down");
  assert.equal(app.stateOf(data.endpoints[1], {}), "unchecked");
  // a sign-in proxy that answers is not enough while the server behind it is gone
  const [proxy, server] = app.probeUrls(dagster);
  assert.equal(app.stateOf(dagster, { [proxy]: true }), "checking");
  assert.equal(app.stateOf(dagster, { [proxy]: true, [server]: false }), "down");
});

test("every UI has a state; endpoints are not on the page, so not counted", () => {
  const byId = app.states(data, { ...up(spark), [app.probeUrls(data.services[2])[0]]: false });
  assert.equal(byId.spark, "up");
  assert.equal(byId.superset, "down");
  assert.deepEqual(app.summary(data, byId), { up: 1, total: 3 });
});

test("a card that is not reachable names the commands of its profiles", () => {
  assert.deepEqual(app.fixCommands(dagster), ["make up PROFILES=etl", "make forward PROFILES=etl"]);
});

test("the command bar finds services, deep links, endpoints, documents and commands", () => {
  const index = app.buildIndex(data);
  const titles = (q) => app.search(index, q).map((e) => e.title);
  assert.equal(titles("").length, index.length);
  assert.equal(titles("dag")[0], "dagster"); // a title that starts with the query comes first
  assert.deepEqual(titles("runs dagster"), ["dagster: Runs"]);
  assert.equal(app.search(index, "s3")[0].copy, "http://localhost:104");
  assert.equal(titles("ARCHITECT")[0], "Architecture");
  assert.equal(titles("demo-m2")[0], "make demo-m2");
  assert.equal(titles("forward bi").length, 1); // one entry per command
  assert.deepEqual(titles("nothing like this"), []);
});

test("a panel shortens the names of its deep links", () => {
  assert.equal(app.chipName("Sales dashboard"), "Sales");
  assert.equal(app.chipName("Account page (sign out, switch persona)"), "Account page");
  assert.equal(app.chipName("Runs"), "Runs");
});

test("the reply-time line spans its box, the slowest at the top", () => {
  assert.equal(app.sparkline([10, 20, 0], 74, 14), "0,7 37,0 74,14");
  assert.equal(app.sparkline([5], 74, 14), "0,0 74,0");
  assert.equal(app.median([30, 10, 20]), 20);
  assert.equal(app.median([]), null);
});

test("a service without a web page is copied, not opened", () => {
  const index = app.buildIndex({ ...data, services: [{ ...spark, ui: false }] });
  assert.deepEqual([index[0].copy, index[0].url], ["http://localhost:100", undefined]);
});

test("a point runs along the corners of a line and stops at its end", () => {
  const path = [[0, 0], [10, 0], [10, 20]];
  assert.equal(plant.pathLength(path), 30);
  assert.deepEqual(plant.along(path, 5), [5, 0, 0]);
  assert.deepEqual(plant.along(path, 20), [10, 10, Math.PI / 2]);
  assert.deepEqual(plant.along(path, 99), [10, 20, Math.PI / 2]);
});

test("a line stops while one of its ends does not answer", () => {
  const link = { from: "a", to: "b" };
  assert.equal(plant.runs(link, {}), true);
  assert.equal(plant.runs(link, { b: "down" }), false);
});

test("a card opens towards the middle of the plant", () => {
  const size = { width: 100, height: 100 };
  assert.deepEqual(plant.cardSide({ x: 10, y: 80 }, size), { up: true, side: "start" });
  assert.deepEqual(plant.cardSide({ x: 90, y: 20 }, size), { up: false, side: "end" });
  assert.deepEqual(plant.cardSide({ x: 50, y: 20 }, size), { up: false, side: "middle" });
});

test("a persona gets only the UIs, deep links, endpoints and belts it can get into", () => {
  const all = {
    ...data,
    zones: [],
    fixtures: [{ id: "raw" }, { name: "no id" }],
    planned: [],
    services: [
      service("spark"),
      service("dagster", { roles: ["data_engineer"] }),
      service("trino", { refused: ["business_user"] }),
      service("superset", { links: [{ name: "Sales", path: "/s" }, { name: "Audit", path: "/a", roles: ["superset-audit"] }] }),
    ],
    endpoints: [{ id: "s3", profiles: ["core"] }, { id: "trino-api", profiles: ["core"], refused: ["business_user"] }],
    links: [{ from: "raw", to: "spark" }, { from: "raw", to: "trino" }, { from: "trino", to: "superset" }],
  };
  const seen = (user) => {
    const shown = app.forUser(all, user);
    return {
      services: shown.services.map((s) => s.id),
      links: shown.services.flatMap((s) => (s.links || []).map((l) => l.name)),
      endpoints: shown.endpoints.map((e) => e.id),
      belts: shown.links.map((l) => `${l.from}>${l.to}`),
    };
  };
  assert.deepEqual(seen({ name: "data_engineer", roles: ["data_engineer"] }), {
    services: ["spark", "dagster", "trino", "superset"], links: ["Sales"], endpoints: ["s3", "trino-api"],
    belts: ["raw>spark", "raw>trino", "trino>superset"]
  });
  assert.deepEqual(seen({ name: "business_user", roles: ["superset-audit"] }), {
    services: ["spark", "superset"], links: ["Sales", "Audit"], endpoints: ["s3"], belts: ["raw>spark", "raw>superset"],
  });
  // who is signed in is unknown: only what nothing limits
  assert.deepEqual(seen({ name: "", roles: [] }).services, ["spark", "superset"]);
  assert.deepEqual(seen({ name: "", roles: [] }).endpoints, ["s3"]);
  const searched = app.buildIndex(app.forUser(all, { name: "business_user", roles: [] })).map((e) => e.title);
  assert.ok(!searched.some((title) => /dagster|trino|audit/i.test(title)));
});

// a small plant: two zones that close, a hidden station in the flows and a hub
function plantFor(hide) {
  const at = (id, x, y, roles) => service(id, { x, y, ...(roles ? { roles } : {}) });
  const fixture = (id, x, y, roles) => ({ id, x, y, ...(roles ? { roles } : {}) });
  return {
    zones: [
      { caption: "Goods in", x: 0, y: 100, w: 180, h: 600, closes: true, roles: ["engineer"] },
      { caption: "Storage", x: 360, y: 373, w: 750, h: 310, closes: true },
      { caption: "Hall, run by Dagster", of: "dagster", x: 200, y: 100, w: 1000, h: 600 },
    ],
    fixtures: [
      fixture("gen", 90, 230), fixture("dlt", 250, 420, ["engineer"]), fixture("rp", 290, 640, ["engineer"]), fixture("raw", 420, 450),
      fixture("bronze", 650, 450), fixture("silver", 790, 450), fixture("gold", 930, 450),
    ],
    planned: [],
    services: [
      at("dagster", 1100, 128, ["engineer"]), at("spark", 535, 290, ["engineer"]), at("trino", 790, 275, hide.trino),
      at("cube", 1070, 275, ["engineer", "chat"]), at("superset", 1310, 190), at("polaris", 790, 628, ["engineer", "scientist"]),
    ],
    endpoints: [],
    links: [
      ["gen", "raw"], ["gen", "dlt"], ["dlt", "raw"], ["gen", "rp"], ["rp", "spark"], ["raw", "spark"], ["spark", "bronze"],
      ["bronze", "trino", ["silver"]], ["trino", "silver"], ["silver", "gold"], ["gold", "trino", ["cube"]], ["trino", "cube"],
      ["cube", "superset"],
    ].map(([from, to, onward]) => ({ from, to, onward, tone: to, path: [[0, 0], [1, 1]] })),
  };
}
const seenBy = (roles, hide = {}) => app.forUser(plantFor(hide), { name: "someone", roles });
const lines = (shown) => shown.links.map((l) => `${l.from}>${l.to}`);
const closed = (shown) => shown.zones.filter((z) => z.closed).map((z) => z.caption);

test("the auditor sees two closed boxes, Trino and Superset, and the flows between them", () => {
  const shown = seenBy([]); // no role of this plant, as the auditor
  assert.deepEqual(closed(shown), ["Goods in", "Storage"]);
  assert.deepEqual(shown.fixtures, []); // no source, loader, broker or vat
  assert.deepEqual(shown.services.map((s) => s.id), ["trino", "superset"]);
  assert.deepEqual(lines(shown), ["box 0>box 1", "box 1>trino", "trino>superset"]); // none back into the box
  const [intake, store, out] = shown.links;
  assert.deepEqual(intake.path, [[180, 400], [360, 400]]); // frame to frame
  assert.deepEqual(store.path, [[790, 373], [790, 275]]);
  assert.deepEqual(out.path, [[790, 275], [790, 190], [1310, 190]]); // past Cube's place, not through it
  // the hall around the closed box is drawn as for everyone, though the auditor has no Dagster
  assert.deepEqual(shown.zones.map((z) => [z.caption, z.closed]), [["Goods in", true], ["Storage", true], ["Hall, run by Dagster", false]]);
});

test("a UI in a box opens the whole box", () => {
  const shown = seenBy(["scientist"]);
  assert.deepEqual(closed(shown), ["Goods in"]);
  assert.deepEqual(shown.fixtures.map((f) => f.id), ["raw", "bronze", "silver", "gold"]);
  assert.deepEqual(shown.services.map((s) => s.id), ["trino", "superset", "polaris"]);
  assert.deepEqual(lines(shown), ["box 0>raw", "bronze>trino", "trino>silver", "silver>gold", "gold>trino", "box 0>bronze", "raw>bronze", "trino>superset"]);
});

test("the engineer sees the whole plant, with the lines as written", () => {
  const all = plantFor({});
  const shown = seenBy(["engineer"]);
  assert.deepEqual(closed(shown), []);
  assert.deepEqual(shown.fixtures, all.fixtures);
  assert.deepEqual(shown.links.map((l) => l.path), all.links.map((l) => l.path));
});

test("with the hub hidden, what comes in goes on only where `onward` says", () => {
  const found = lines(seenBy(["chat"], { trino: ["engineer"] }));
  assert.deepEqual(found.sort(), ["box 0>box 1", "box 1>cube", "cube>superset"]); // no gold>silver
});
