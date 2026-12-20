#!/bin/bash
# The `dagster-daemon` container runs two processes: the code server (runs launched from the UI execute here) and the
# daemon. If either exits, the container exits so the failure is visible.
set -euo pipefail
# the asset graph reads the dbt manifest at import; it is parsed here because it holds values from the environment
dbt parse --quiet --project-dir /opt/dagster/code/transform --profiles-dir /opt/dagster/code/transform
dagster api grpc --host 0.0.0.0 --port "${DAGSTER_GRPC_PORT:?}" --module-name orchestration.definitions --working-directory /opt/dagster/code &
dagster-daemon run --workspace /opt/dagster/home/workspace.yaml &
trap 'kill $(jobs -p) 2>/dev/null || true' TERM INT
status=0
wait -n || status=$?
kill $(jobs -p) 2>/dev/null || true
wait || true
exit "$status"
