import json
import os
import urllib.parse
import urllib.request

import duckdb
import trino
from pyspark.sql import SparkSession

env = os.environ
duckdb.connect().execute("LOAD httpfs; LOAD iceberg; LOAD avro")
form = {
    "grant_type": "client_credentials",
    "client_id": "svc-notebooks",
    "client_secret": env["KEYCLOAK_SVC_NOTEBOOKS_SECRET"],
}
request = urllib.request.Request(env["KEYCLOAK_TOKEN_URL"], data=urllib.parse.urlencode(form).encode())
r = urllib.request.urlopen(request, timeout=20)
conn = trino.dbapi.connect(
    host=env["TRINO_HOST"],
    port=int(env["TRINO_TLS_PORT"]),
    user="service-account-svc-notebooks",
    http_scheme="https",
    auth=trino.auth.JWTAuthentication(json.load(r)["access_token"]),
    verify=env["TRINO_CA"],
)
c = conn.cursor()
c.execute("SELECT 1")
assert c.fetchone()[0] == 1
assert SparkSession.builder.getOrCreate().sql("SELECT 1").first()[0] == 1
