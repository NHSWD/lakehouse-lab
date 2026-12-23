// deploy/config/dagster/proxy.js: who passes the Dagster login proxy (ADR-0013).
const test = require('node:test');
const assert = require('node:assert');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const file = pathToFileURL(path.join(__dirname, '../../deploy/config/dagster/proxy.js'));
const basic = (text) => 'Basic ' + Buffer.from(text).toString('base64');

async function login(headersIn, remoteAddress = '10.0.0.7', password = 's3cret') {
  const proxy = (await import(file)).default;
  if (password === null) delete process.env.DAGSTER_PROXY_PASSWORD;
  else process.env.DAGSTER_PROXY_PASSWORD = password;
  return proxy.login({ headersIn, remoteAddress });
}

test('a request from another pod needs the password', async () => {
  for (const headers of [
    {},
    { 'Dagster-Cloud-Api-Token': 'wrong' },
    { Authorization: basic('dagster:wrong') },
    { Authorization: 'Bearer s3cret' },
    { Authorization: 'Basic' },
  ]) {
    assert.strictEqual(await login(headers), '', JSON.stringify(headers));
  }
});

test('the token header and basic auth with any user name pass', async () => {
  assert.strictEqual(await login({ 'Dagster-Cloud-Api-Token': 's3cret' }), 'ok');
  assert.strictEqual(await login({ Authorization: basic('someone@example.org:s3cret') }), 'ok');
});

test('a port-forward, which connects from inside the pod, passes', async () => {
  assert.strictEqual(await login({}, '127.0.0.1'), 'ok');
});

test('without a configured password only the port-forward passes', async () => {
  assert.strictEqual(await login({ Authorization: basic('dagster:') }, '10.0.0.7', null), '');
  assert.strictEqual(await login({ 'Dagster-Cloud-Api-Token': '' }, '10.0.0.7', ''), '');
});
