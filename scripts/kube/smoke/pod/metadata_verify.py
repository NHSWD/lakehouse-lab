# INGEST_SOURCE is governance/ingest.py, which the pod's image does not have
import os
import sys

g = {"__name__": "ingest"}
exec(compile(os.environ.pop("INGEST_SOURCE"), "ingest.py", "exec"), g)
api = "http://openmetadata-server:8585/api"
os.environ["OPENMETADATA_API"] = api
headers = {"Authorization": "Bearer " + g["om_token"](api)}
try:
    g["request"]("GET", api + "/v1/services/databaseServices/name/" + g["TRINO_SERVICE"], headers=headers)
except RuntimeError as e:
    if "HTTP 404" not in str(e):
        raise
    print("skip: metadata checks (no ingested Trino service; run make demo-m2, make metadata-ingest)")
else:
    sys.exit(g["verify"]())
