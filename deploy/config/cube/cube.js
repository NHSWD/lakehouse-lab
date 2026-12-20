// Cube configuration (ADR-0007 s1, s2). The models are in semantic/ (AI1), mounted at /cube/conf/model.
// SQL API login: the shared password is the secret in .env (CUBE_SQL_PASSWORD); only known personas may connect, and the
// user name becomes the security context.
// Trino connection (G4): every query runs as `svc-cube` (a Keycloak client-credentials token, sent as a Bearer) with the
// Trino user set to the persona, so Trino applies the persona's masks and row filters and its `impersonation` rule decides
// whether `svc-cube` may be that persona. The audit row then has principal svc-cube, user = persona, agent_account = svc-cube.
// G5 (ADR-0008 s3, s4): checkAuth also accepts the chat's agent token (separate secret, persona allow-list without `auditor`); the
// validated `agent` claim becomes a Trino client tag, so the audit row names the persona, svc-cube and ai-agent.
const { PrestoDriver } = require("@cubejs-backend/prestodb-driver");
const jwt = require("jsonwebtoken"); // bundled with Cube; Cube's own `jwt` option takes one key, and the agent token needs a second

const AGENT = "ai-agent";
const AGENT_MAX_LIFETIME_S = 300; // ADR-0008 s3
const NOT_AGENT_PERSONAS = ["data_engineer"]; // no chat role; the auditor is not in CUBE_SQL_PERSONAS at all
const PERSONAS = (process.env.CUBE_SQL_PERSONAS || "").split(",").map((p) => p.trim()).filter(Boolean); // from .env
const SERVICE_USER = "service-account-svc-cube";
const REFRESH_MARGIN_MS = 60 * 1000; // renew a minute before expiry (access.token.lifespan of svc-cube is 900 s)

// The agent may act as the SQL personas (CUBE_SQL_PERSONAS) minus NOT_AGENT_PERSONAS (data_engineer); the auditor is not in CUBE_SQL_PERSONAS, so never.
const AGENT_PERSONAS = PERSONAS.filter((p) => !NOT_AGENT_PERSONAS.includes(p));

// Cube logs the token a failed authentication presented (`token`), which would put a near-valid credential in the log
// (#213). The default production logger, with that value replaced; the rest of the event is unchanged.
const { createLogger } = require("@cubejs-backend/server-core/dist/src/core/logger"); // bundled with Cube
const baseLogger = createLogger(true, process.env.CUBEJS_LOG_LEVEL || "warn");
const logger = (type, params) => baseLogger(type, params && "token" in params ? { ...params, token: "[redacted]" } : params);

// Cube answers 500 for a plain Error and 403 for its own CubejsHandlerError.
let HandlerError = null;
try {
  HandlerError = require("@cubejs-backend/api-gateway/dist/src/cubejs-handler-error").CubejsHandlerError;
} catch (e) {
  // not inside the Cube image: a plain Error is still a refusal
}
const refuse = (message) => (HandlerError ? new HandlerError(403, "Forbidden", message) : new Error(message));

// checkAuth: an agent token (AI_AGENT_JWT_SECRET) or any other REST token (CUBEJS_API_SECRET) that makes no agent claim.
function checkAuth(req, auth, env = process.env) {
  const token = String(auth || "").replace(/^Bearer /i, "");
  const verify = (secret) => jwt.verify(token, secret, { algorithms: ["HS256"] });
  let agent = null;
  try {
    agent = verify(env.AI_AGENT_JWT_SECRET);
  } catch (e) {
    if (e.name === "TokenExpiredError") throw refuse("token expired");
    // not signed with the agent secret: try the API secret below
  }
  if (agent) {
    const now = Date.now() / 1000;
    if (agent.agent !== AGENT) throw refuse("not an agent token");
    if (!AGENT_PERSONAS.includes(agent.user)) throw refuse(`persona not allowed for the agent: ${agent.user}`);
    if (typeof agent.exp !== "number" || agent.exp - (agent.iat ?? now) > AGENT_MAX_LIFETIME_S) throw refuse("agent token without exp or too long-lived");
    req.securityContext = { user: agent.user, agent: AGENT };
    return;
  }
  let payload;
  try {
    payload = verify(env.CUBEJS_API_SECRET);
  } catch (e) {
    throw refuse(e.message);
  }
  if (payload.agent !== undefined) throw refuse("agent claim without the agent secret"); // a forged tag is refused
  req.securityContext = payload;
}

let cached = { token: null, expiresAt: 0, pending: null };

// One client-credentials login shared by all concurrent queries; a failed login is not cached.
async function serviceToken() {
  if (cached.token && Date.now() < cached.expiresAt - REFRESH_MARGIN_MS) return cached.token;
  if (!cached.pending) {
    cached.pending = (async () => {
      const res = await fetch(process.env.KEYCLOAK_TOKEN_URL, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: new URLSearchParams({
          grant_type: "client_credentials",
          client_id: "svc-cube",
          client_secret: process.env.KEYCLOAK_SVC_CUBE_SECRET,
        }),
      });
      if (!res.ok) throw new Error(`svc-cube token request failed: HTTP ${res.status}`);
      const body = await res.json();
      cached = { token: body.access_token, expiresAt: Date.now() + body.expires_in * 1000, pending: null };
      return cached.token;
    })().finally(() => {
      cached.pending = null;
    });
  }
  return cached.pending;
}

// Cube calls driverFactory once per orchestrator and keeps the driver, and presto-client copies `custom_auth` once, so a
// token passed to the constructor expires under a cached driver (#248). Instead, wait for a fresh token before each query
// (all of them go through queryPromised) and read the header from the cache on every HTTP request, so the status polls of
// a long query pick up a renewed token too.
function keepTokenFresh(driver) {
  Object.defineProperty(driver.client, "authorization", {
    get: () => {
      serviceToken().catch(() => {}); // renews inside the margin; a failure surfaces at the next query
      return `Bearer ${cached.token}`;
    },
  });
  const run = driver.queryPromised.bind(driver);
  driver.queryPromised = async (...args) => {
    await serviceToken();
    return run(...args);
  };
  return driver;
}

module.exports = {
  logger,
  checkSqlAuth: async (req, user) => {
    if (!PERSONAS.includes(user)) throw new Error(`unknown persona: ${user}`);
    return {
      password: process.env.CUBE_SQL_PASSWORD,
      securityContext: { user },
    };
  },
  checkAuth,
  // `agent` is part of both ids: a driver cached without the tag is never reused with it (and the other way round)
  contextToAppId: ({ securityContext }) => `CUBE_APP_${securityContext?.user ?? "anonymous"}_${securityContext?.agent ?? "none"}`,
  contextToOrchestratorId: ({ securityContext }) =>
    `CUBE_ORCH_${securityContext?.user ?? "anonymous"}_${securityContext?.agent ?? "none"}`,
  driverFactory: async ({ securityContext }) => {
    // REST tokens skip checkSqlAuth, so the allow-list applies here too.
    const persona = securityContext?.user;
    if (persona != null && !PERSONAS.includes(persona)) throw new Error(`unknown persona: ${persona}`);
    // no persona (start-up connection test): connect as the service account itself, which has no grants
    const user = persona ?? SERVICE_USER;
    // audit-only tag; set only for a context that checkAuth built from a verified agent token (never from a request header)
    const agent = securityContext?.agent === AGENT ? { source: "cube-rest", headers: { "X-Trino-Client-Tags": AGENT } } : {};
    const driver = new PrestoDriver({
      engine: "trino",
      useSelectTestConnection: true, // Trino has no /v1/node, which the default test calls
      user,
      custom_auth: `Bearer ${await serviceToken()}`,
      ...agent,
    });
    return keepTokenFresh(driver);
  },
};
