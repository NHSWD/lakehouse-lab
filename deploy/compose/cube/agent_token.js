// Agent token validation for Cube REST (ADR-0008 s3, s4). Pure Node (HS256 with crypto), no Cube or npm dependency,
// so tests/unit/test_agent_token.py can run it with `node`.
// The chat signs {user: <persona>, agent: "ai-agent", exp} with AI_AGENT_JWT_SECRET, a secret that is not CUBEJS_API_SECRET.
// Trust boundary: the `agent` claim counts only when the signature verifies with the agent secret.
const crypto = require("crypto");

const AGENT = "ai-agent";
const MAX_LIFETIME_S = 300; // ADR-0008 s3: at most 5 minutes
// Never `auditor` (it reads the audit log, not data through an agent) and never `data_engineer` (no write or admin path via chat).
const AGENT_PERSONAS = ["analyst", "regional_analyst", "data_scientist", "business_user"];

// Cube answers 500 for a plain Error and 403 for its own CubejsHandlerError: a refused token is a 403 (still refused without it).
let HandlerError = null;
try {
  HandlerError = require("@cubejs-backend/api-gateway/dist/src/cubejs-handler-error").CubejsHandlerError;
} catch (e) {
  // not inside the Cube image (the unit tests run this file with plain node)
}
const refuse = (message) =>
  HandlerError ? new HandlerError(403, "Forbidden", message) : Object.assign(new Error(message), { status: 403 });
const b64 = (s) => Buffer.from(s, "base64url");

// Returns the payload of a valid HS256 token or throws. `exp` is checked when present and required when `requireExp`; `nbf` is honoured.
function verifyHs256(token, secret, now = Date.now() / 1000, requireExp = true) {
  if (!secret) throw refuse("no signing secret configured");
  const parts = String(token || "").replace(/^Bearer /i, "").split(".");
  if (parts.length !== 3) throw refuse("malformed token");
  let header;
  try {
    header = JSON.parse(b64(parts[0]).toString());
  } catch (e) {
    throw refuse("malformed token");
  }
  if (header.alg !== "HS256") throw refuse("unsupported algorithm"); // never `none`, never RS/HS confusion
  const expected = crypto.createHmac("sha256", secret).update(`${parts[0]}.${parts[1]}`).digest();
  const given = b64(parts[2]);
  if (given.length !== expected.length || !crypto.timingSafeEqual(given, expected)) throw refuse("bad signature");
  let payload;
  try {
    payload = JSON.parse(b64(parts[1]).toString());
  } catch (e) {
    throw refuse("malformed token");
  }
  if (typeof payload.exp === "number" ? payload.exp <= now : requireExp) throw refuse("token expired or without exp");
  if (typeof payload.nbf === "number" && payload.nbf > now) throw refuse("token not yet valid");
  return payload;
}

// The security context of an agent token: persona on the allow-list, agent claim exactly "ai-agent", short lifetime.
function agentContext(token, secret, now = Date.now() / 1000) {
  const p = verifyHs256(token, secret, now);
  if (p.agent !== AGENT) throw refuse("not an agent token");
  if (!AGENT_PERSONAS.includes(p.user)) throw refuse(`persona not allowed for the agent: ${p.user}`);
  const issued = typeof p.iat === "number" ? p.iat : null;
  if (p.exp - (issued ?? now) > MAX_LIFETIME_S) throw refuse("agent token lives too long");
  return { user: p.user, agent: AGENT };
}

// Cube's checkAuth: an agent token (agent secret) or any other REST token (CUBEJS_API_SECRET) that does not claim to be an agent.
function checkAuth(req, auth, env = process.env, now = Date.now() / 1000) {
  try {
    req.securityContext = agentContext(auth, env.AI_AGENT_JWT_SECRET, now);
    return;
  } catch (agentError) {
    if (agentError.message !== "bad signature" && agentError.message !== "malformed token") throw agentError;
  }
  const p = verifyHs256(auth, env.CUBEJS_API_SECRET, now, false); // as before: no exp needed
  if (p.agent !== undefined) throw refuse("agent claim without the agent secret"); // a forged tag is refused
  req.securityContext = p;
}

module.exports = { AGENT, AGENT_PERSONAS, MAX_LIFETIME_S, verifyHs256, agentContext, checkAuth };
