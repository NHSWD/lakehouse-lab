// Agent token (ADR-0008 s3): checkAuth with the two secrets. Piped to `node` in the cube pod.
const jwt = require("jsonwebtoken");
const { checkAuth } = require("/cube/conf/cube.js");
const e = process.env, now = Math.floor(Date.now() / 1000);
const agent = (user, claims = {}, secret = e.AI_AGENT_JWT_SECRET) =>
  jwt.sign({ user, agent: "ai-agent", iat: now, exp: now + 300, ...claims }, secret);
const run = (t) => { const req = {}; try { checkAuth(req, t); return req.securityContext; } catch (err) { return err.message; } };
const bad = [
  ["auditor", agent("auditor")], ["data_engineer", agent("data_engineer")], ["unknown persona", agent("mallory")],
  ["agent claim signed with the API secret", agent("analyst", {}, e.CUBEJS_API_SECRET)],
  ["expired", agent("analyst", { iat: now - 400, exp: now - 100 })], ["lives an hour", agent("analyst", { exp: now + 3600 })],
  ["wrong secret", agent("analyst", {}, "x")],
].filter(([, t]) => typeof run(t) !== "string").map(([n]) => n);
if (bad.length) throw new Error(`accepted: ${bad}`);
for (const p of ["analyst", "regional_analyst", "data_scientist", "business_user"]) {
  if (run(agent(p)).agent !== "ai-agent") throw new Error(`agent token for ${p} refused`);
}
if (run(jwt.sign({ user: "analyst" }, e.CUBEJS_API_SECRET)).user !== "analyst") throw new Error("plain REST token refused");
