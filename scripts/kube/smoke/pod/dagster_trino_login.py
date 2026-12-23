import sys

sys.path.insert(0, "/opt/dagster/code")
from orchestration import trino_auth  # noqa: E402

c = trino_auth.connect("svc-dagster").cursor()
c.execute("SELECT 1")
assert c.fetchall() == [[1]]
