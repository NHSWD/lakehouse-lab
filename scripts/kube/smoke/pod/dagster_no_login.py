# run in a pod the NetworkPolicy admits to the webserver; /server_info is open and shows that the network lets it
# through. The last two paths only look like /server_info after nginx has decoded them. Prints `done` alone when every
# request is refused.
import base64
import time
import urllib.error
import urllib.request


def ask(path, headers=None, data=None):
    req = urllib.request.Request("http://dagster-webserver:3000" + path, data=data, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode(errors="replace")
    except urllib.error.HTTPError as e:
        return e.code, ""


for _ in range(30):
    try:
        ask("/server_info")
        break
    except OSError:
        time.sleep(1)
if ask("/server_info")[0] != 200:
    raise SystemExit(print("cannot reach /server_info"))
query = b'{"query": "{ version }"}'
json_type = {"Content-Type": "application/json"}
wrong = {"Authorization": "Basic " + base64.b64encode(b"dagster:wrong").decode()}
for label, path, headers, data in (
    ("the UI without a login", "/", {}, None),
    ("GraphQL without a login", "/graphql", json_type, query),
    ("a wrong token", "/graphql", {**json_type, "Dagster-Cloud-Api-Token": "wrong"}, query),
    ("a wrong password", "/graphql", {**json_type, **wrong}, query),
):
    status = ask(path, headers, data)[0]
    if status != 401:
        print(f"{label}: answered {status}")
for path in ("/graphql/..%2fserver_info", "/logs/x%2f..%2f..%2fserver_info"):
    status, body = ask(path)
    if status != 401 and "dagster_version" not in body:
        print(f"{path} reached another route")
print("done")
