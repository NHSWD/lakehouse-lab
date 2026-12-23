import json
import os
import ssl
import urllib.error
import urllib.request


def get(url):
    return urllib.request.urlopen(url, timeout=20).read().decode()


realm = os.environ["KEYCLOAK_REALM"]
d = json.loads(get(f"http://keycloak:8080/realms/{realm}/.well-known/openid-configuration"))
assert d["token_endpoint"].endswith("/protocol/openid-connect/token"), d
assert json.loads(get("http://openmetadata:8585/api/v1/system/version"))["version"]
ctx = ssl.create_default_context(cafile="/etc/trino-tls/ca.pem")
req = urllib.request.Request("https://trino:8443/v1/statement", data=b"SELECT 1", headers={"X-Trino-User": "x"})
try:
    urllib.request.urlopen(req, timeout=20, context=ctx)
    raise SystemExit("Trino HTTPS answered without a token")
except urllib.error.HTTPError as e:
    assert e.code == 401, e.code
