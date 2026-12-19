// Cube keeps its Trino driver, so the svc-cube token must be renewed on a driver that already exists (#248).
// Loads cube.js with the modules of the Cube image replaced, a fake Keycloak and a fake clock. The fake driver
// behaves like PrestoDriver with presto-client: `custom_auth` is copied once, and each request reads
// `client.authorization`.
const Module = require("module");
const assert = require("assert");
const path = require("path");
const test = require("node:test");
class PrestoDriver {
  constructor(config) { this.client = { authorization: config.custom_auth }; }
  query() { return this.queryPromised(); }
  async queryPromised() { return this.client.authorization; }
}
const stubs = {
  "@cubejs-backend/prestodb-driver": { PrestoDriver },
  "@cubejs-backend/server-core/dist/src/core/logger": { createLogger: () => () => {} },
  jsonwebtoken: {},
};
const load = Module._load;
Module._load = (name, ...rest) => stubs[name] ?? load(name, ...rest);

let now = 0, logins = 0;
Date.now = () => now;
global.fetch = async () => {
  const access_token = `t${++logins}`;
  return { ok: true, json: async () => ({ access_token, expires_in: 900 }) };
};
process.env.CUBE_SQL_PERSONAS = "analyst";
const { driverFactory } = require(path.resolve(__dirname, "../../deploy/compose/cube/cube.js"));

test("a cached driver gets a renewed token", async () => {
  const driver = await driverFactory({ securityContext: { user: "analyst" } });
  assert.strictEqual(await driver.query(), "Bearer t1");
  now = 800e3; // inside the lifetime, outside the margin
  assert.strictEqual(await driver.query(), "Bearer t1");
  now = 2000e3; // long expired: the first query after an idle spell already has a new token
  assert.strictEqual(await driver.query(), "Bearer t2");
  // status polls of a running query: no new query, the header still moves on once the margin is reached
  now += 850e3;
  driver.client.authorization;
  await new Promise(setImmediate);
  assert.strictEqual(driver.client.authorization, "Bearer t3");
  assert.strictEqual(logins, 3);
});
