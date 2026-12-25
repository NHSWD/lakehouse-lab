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

test("every entry has a state, and only checked entries are counted", () => {
  const byId = app.states(data, { ...up(spark, data.endpoints[0]), [app.probeUrls(data.services[2])[0]]: false });
  assert.equal(byId.spark, "up");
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

test("wires show when marked so or while an end is pointed at; data lines are not wires", () => {
  const links = [{ from: "a", to: "b", path: [] }, { from: "d", to: "a", always: true }, { from: "k", to: "a" }];
  assert.deepEqual(plant.shownWires(links, null), [links[1]]);
  assert.deepEqual(plant.shownWires(links, "a"), links.slice(1));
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
