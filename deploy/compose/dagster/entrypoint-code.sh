#!/bin/bash
# The `dagster-daemon` container runs two processes: the code server (runs launched from the UI execute here) and the
# daemon. If either exits, the container exits so the failure is visible.
set -euo pipefail
dagster api grpc --host 0.0.0.0 --port 4000 --python-file /opt/dagster/code/definitions.py &
dagster-daemon run --workspace /opt/dagster/home/workspace.yaml &
trap 'kill $(jobs -p) 2>/dev/null || true' TERM INT
status=0
wait -n || status=$?
kill $(jobs -p) 2>/dev/null || true
wait || true
exit "$status"
