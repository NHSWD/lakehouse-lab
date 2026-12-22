// Who may pass the Dagster login proxy (ADR-0013). "ok" lets the request through, anything else is answered 401.
function login(r) {
  // kubectl port-forward (make forward, smoke, demos) connects from inside the pod and needs cluster access already
  if (r.remoteAddress === '127.0.0.1') return 'ok';
  const password = process.env.DAGSTER_PROXY_PASSWORD;
  if (!password) return '';
  if (r.headersIn['Dagster-Cloud-Api-Token'] === password) return 'ok'; // OpenMetadata and dagster-exporter
  // njs has no destructuring
  const auth = (r.headersIn.Authorization || '').split(' ');
  if (auth[0] !== 'Basic' || !auth[1]) return '';
  // oauth2-proxy sends the signed-in user's name, so only the password is compared
  const text = Buffer.from(auth[1], 'base64').toString();
  return text.slice(text.indexOf(':') + 1) === password ? 'ok' : '';
}

export default { login };
