// Cube to Trino through driverFactory, and the persona allow-list. Piped to `node` in the cube pod.
const config = require("/cube/conf/cube.js");
const connect = async (securityContext) => (await config.driverFactory({ securityContext })).testConnection();
(async () => {
  await connect({}); // start-up connection, no persona
  await connect({ user: "analyst" });
  const refused = await connect({ user: "mallory" }).then(() => "accepted", (e) => e.message);
  if (refused !== "unknown persona: mallory") throw new Error(`unknown persona was not refused: ${refused}`);
})().catch((e) => { console.error(e.message); process.exit(1); });
