import json
import os
import urllib.request

url = f"http://keycloak:8080/realms/{os.environ['KEYCLOAK_REALM']}/.well-known/openid-configuration"
print(json.load(urllib.request.urlopen(url))["issuer"])
