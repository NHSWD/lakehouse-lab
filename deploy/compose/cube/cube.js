// Cube configuration (ADR-0007 s1, s2). The models are in semantic/ (AI1), mounted at /cube/conf/model.
// SQL API login: the shared password is the secret in .env (CUBE_SQL_PASSWORD); only known personas may connect, and the
// user name becomes the security context.
// Trino connection (G4): every query runs as `svc-cube` (a Keycloak client-credentials token, sent as a Bearer) with the
// Trino user set to the persona, so Trino applies the persona's masks and row filters and its `impersonation` rule decides
// whether `svc-cube` may be that persona. The audit row then has principal svc-cube, user = persona, agent_account = svc-cube.
const { PrestoDriver } = require("@cubejs-backend/prestodb-driver");

const PERSONAS = (process.env.CUBE_SQL_PERSONAS || "").split(",").map((p) => p.trim()).filter(Boolean); // from .env
const SERVICE_USER = "service-account-svc-cube";
const REFRESH_MARGIN_MS = 60 * 1000; // renew a minute before expiry (access.token.lifespan of svc-cube is 900 s)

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

module.exports = {
  checkSqlAuth: async (req, user) => {
    if (!PERSONAS.includes(user)) throw new Error(`unknown persona: ${user}`);
    return {
      password: process.env.CUBE_SQL_PASSWORD,
      securityContext: { user },
    };
  },
  contextToAppId: ({ securityContext }) => `CUBE_APP_${securityContext?.user ?? "anonymous"}`,
  contextToOrchestratorId: ({ securityContext }) => `CUBE_ORCH_${securityContext?.user ?? "anonymous"}`,
  driverFactory: async ({ securityContext }) => {
    // REST tokens skip checkSqlAuth, so the allow-list applies here too.
    const persona = securityContext?.user;
    if (persona != null && !PERSONAS.includes(persona)) throw new Error(`unknown persona: ${persona}`);
    // no persona (start-up connection test): connect as the service account itself, which has no grants
    const user = persona ?? SERVICE_USER;
    return new PrestoDriver({
      engine: "trino",
      useSelectTestConnection: true, // Trino has no /v1/node, which the default test calls
      user,
      custom_auth: `Bearer ${await serviceToken()}`,
    });
  },
};
