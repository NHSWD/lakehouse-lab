// The overview page (#430): URL building, grouping, states, command bar matching, stages and reply-time lines.
const test = require("node:test");
const assert = require("node:assert/strict");
const app = require("../../deploy/config/portal/app.js");

// the ports are arbitrary: the page takes them from services.json
const service = (id, extra = {}) => ({ id, name: id, stage: "process", port: 100, probe: "/ok", text: "", profiles: ["etl"], ...extra });
const data = {
  repo: "https://example.test/repo",
  stages: [{ id: "process", name: "Process" }, { id: "use", name: "Use" }],
  planned: [{ stage: "use", name: "Audit", text: "Planned" }],
  services: [
    service("spark"),
    service("dagster", { port: 101, needs: [{ port: 102, probe: "/info" }], links: [{ name: "Runs", path: "/runs" }] }),
    service("superset", { stage: "use", port: 103, profiles: ["bi"] }),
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

test("services stand on their stage, in the order of the stages", () => {
  const stages = app.staged(data).map((s) => [s.id, s.services.map((x) => x.id), s.planned.length]);
  assert.deepEqual(stages, [["process", ["spark", "dagster"], 0], ["use", ["superset"], 1]]);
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

test("data arrows always show, the others with the active service", () => {
  const links = [{ from: "a", to: "b" }, { from: "k", to: "a", kind: "signin" }, { from: "d", to: "b", kind: "meta" }];
  assert.deepEqual(app.shownLinks(links, null), links.slice(0, 1));
  assert.deepEqual(app.shownLinks(links, "a"), links.slice(0, 2));
});

test("a swaying arm bends its halves apart and keeps its ends", () => {
  const box = (left, top) => ({ left, top, right: left + 10, bottom: top + 10 });
  assert.equal(app.curve(box(0, 0), box(30, 20), 4), "M10,5 C20,9 20,21 30,25");
  assert.equal(app.curve(box(0, 0), box(0, 30), 4), "M5,10 C9,20 1,20 5,30");
});

test("an arrow leaves and enters the facing edges", () => {
  const box = (left, top) => ({ left, top, right: left + 10, bottom: top + 10 });
  assert.equal(app.curve(box(0, 0), box(30, 20)), "M10,5 C20,5 20,25 30,25");
  assert.equal(app.curve(box(30, 20), box(0, 0)), "M30,25 C20,25 20,5 10,5");
  assert.equal(app.curve(box(0, 0), box(0, 30)), "M5,10 C5,20 5,20 5,30");
  assert.equal(app.curve(box(0, 30), box(0, 0)), "M5,30 C5,20 5,20 5,10");
});

test("a service without a web page is copied, not opened", () => {
  const index = app.buildIndex({ ...data, services: [{ ...spark, ui: false }] });
  assert.deepEqual([index[0].copy, index[0].url], ["http://localhost:100", undefined]);
});

test("an arm marked so is always shown, and one led under dips below both ends", () => {
  const links = [{ from: "p", to: "t", kind: "meta", always: true }];
  assert.deepEqual(app.shownLinks(links, null), links);
  const box = (left, top) => ({ left, top, right: left + 10, bottom: top + 10 });
  assert.equal(app.under(box(0, 0), box(30, 20)), "M5,10 C5,102 35,102 35,30");
});

test("the armour has a plate every step and a barb on every third", () => {
  const plates = app.armor("M0,0 C10,0 30,0 40,0", 8);
  assert.equal(plates.match(/Z/g).length, 4); // plates at 8, 16 and 24, one barb
  assert.ok(plates.startsWith("M4.0,"));
});

test("an arm on its way out is the first part of its path", () => {
  const d = "M0,0 C10,0 30,0 40,0";
  assert.equal(app.reach(d, 1), d);
  assert.equal(app.reach(d, 0.5), "M0,0 C5,0 12.5,0 20,0");
});
