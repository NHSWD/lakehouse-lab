// Cube configuration (ADR-0007 s1, s2). The models are in semantic/ (AI1), mounted at /cube/conf/model.
// SQL API login: the shared password is the secret in .env (CUBE_SQL_PASSWORD); only known personas may connect, and the
// user name becomes the security context. The per-persona Trino connection (driverFactory: svc-cube Bearer + user = persona
// over HTTPS) is added by G4/AI1 once the Keycloak client exists.
const PERSONAS = ["data_engineer", "analyst", "regional_analyst", "business_user", "data_scientist"];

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
};
