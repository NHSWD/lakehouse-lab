import json
import os
import urllib.parse
import urllib.request

form = {
    "grant_type": "client_credentials",
    "client_id": "svc-e2e",
    "client_secret": os.environ["KEYCLOAK_SVC_E2E_SECRET"],
}
url = f"http://keycloak:8080/realms/{os.environ['KEYCLOAK_REALM']}/protocol/openid-connect/token"
response = urllib.request.urlopen(url, urllib.parse.urlencode(form).encode(), timeout=20)
print(json.load(response)["access_token"])
