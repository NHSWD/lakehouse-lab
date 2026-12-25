// The overview page (#430): URL building, grouping, states, command bar matching and the map's projection.
const test = require("node:test");
const assert = require("node:assert/strict");
const app = require("../../deploy/config/portal/app.js");
const scene = require("../../deploy/config/portal/scene.js");

// the ports are arbitrary: the page takes them from services.json
const service = (id, extra = {}) => ({ id, name: id, group: "build", port: 100, probe: "/ok", text: "", profiles: ["etl"], ...extra });
const data = {
  repo: "https://example.test/repo",
  groups: [{ id: "analyse", name: "Analyse" }, { id: "build", name: "Build" }],
  services: [
    service("spark"),
    service("dagster", { port: 101, needs: [{ port: 102, probe: "/info" }], links: [{ name: "Runs", path: "/runs" }] }),
    service("superset", { group: "analyse", port: 103, profiles: ["bi"] }),
  ],
  endpoints: [
    { id: "s3", name: "S3", port: 104, probe: "/", text: "storage", profiles: ["core"] },
    { id: "postgres", name: "Postgres", port: 105, scheme: "postgresql", text: "databases", profiles: ["core"] },
  ],
  nodes: [{ id: "iceberg", needs: ["s3"] }, { id: "sources", follows: "spark" }],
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

test("services are grouped in the order of the groups", () => {
  const groups = app.grouped(data).map((g) => [g.id, g.services.map((s) => s.id)]);
  assert.deepEqual(groups, [["analyse", ["superset"]], ["build", ["spark", "dagster"]]]);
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

test("map nodes take their state from the services, and only checked entries are counted", () => {
  const byId = app.states(data, { ...up(spark, data.endpoints[0]), [app.probeUrls(data.services[2])[0]]: false });
  assert.equal(byId.iceberg, "up");
  assert.equal(byId.sources, "up");
  assert.equal(byId.superset, "down");
  assert.deepEqual(app.summary(data, byId), { up: 2, total: 4 });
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

test("ages are whole seconds", () => {
  assert.equal(app.ago(200), "just now");
  assert.equal(app.ago(9600), "10 s ago");
});

test("the projection centres the origin, shrinks what is far and looks from above", () => {
  const view = { width: 800, height: 400, zoom: 1 };
  const level = { yaw: 0, pitch: 0 };
  const origin = scene.project([0, 0, 0], level, view);
  assert.deepEqual([origin.x, origin.y, origin.scale], [400, 200, 1]);
  const near = scene.project([100, 100, -300], level, view);
  const far = scene.project([100, 100, 300], level, view);
  assert.ok(near.scale > 1 && far.scale < 1);
  assert.ok(near.x > far.x && far.x > 400 && near.y < 200);
  assert.ok(scene.project([0, 0, 300], { yaw: 0, pitch: 0.4 }, view).y < 200);
  const turned = scene.project([100, 0, 0], { yaw: Math.PI / 2, pitch: 0 }, view);
  assert.ok(Math.abs(turned.x - 400) < 1e-9 && turned.depth > 99);
});

test("only paths between two reachable ends carry pulses, and their number is limited", () => {
  const links = [{ from: "sources", to: "spark" }, { from: "spark", to: "iceberg" }, { from: "iceberg", to: "trino" }];
  const live = scene.livePaths(links, { sources: "up", spark: "up", iceberg: "up", trino: "down" });
  assert.deepEqual(live, links.slice(0, 2));
  assert.deepEqual(scene.livePaths(links, { sources: "checking" }), []);
  assert.equal(scene.pulsesPerPath(0), 0);
  for (const paths of [1, 10, 30, 100]) assert.ok(scene.pulsesPerPath(paths) * paths <= scene.MAX_PULSES);
});
