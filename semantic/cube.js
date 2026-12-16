// Cube configuration (ADR-0007 s2). Superset connects to the SQL API as the logged-in persona; Trino sees
// principal svc-cube (Bearer) and session user = persona, so masks and row filters in rules.json apply.
const PERSONAS = ["data_engineer", "analyst", "regional_analyst", "data_scientist", "business_user"];

module.exports = {
  checkSqlAuth: async (req, user) => {
    if (!PERSONAS.includes(user)) throw new Error(`unknown persona ${user}`);
    return {
      password: process.env.CUBEJS_SQL_PASSWORD,
      securityContext: { user },
    };
  },
  canSwitchSqlUser: async (current, user) => PERSONAS.includes(user),
  contextToAppId: ({ securityContext }) => `CUBE_APP_${securityContext.user}`,
  contextToOrchestratorId: ({ securityContext }) => `CUBE_APP_${securityContext.user}`,
  driverFactory: ({ securityContext }) => ({
    type: "trino",
    user: securityContext.user,
    custom_auth: `Bearer ${process.env.CUBEJS_TRINO_SVC_JWT}`,
  }),
};
