#!/usr/bin/env bash
# Deny Edit/Write on generated files; regenerate them instead (see CLAUDE.md Gotchas).
command -v jq >/dev/null || exit 0  # fail open if jq is missing
f=$(jq -r '.tool_input.file_path // ""' <<<"$(cat)")
if [[ "$f" =~ (^|/)uv\.lock$ ]] \
  || [[ "$f" =~ (^|/)deploy/k8s/[^/]+/Chart\.lock$ ]] \
  || [[ "$f" =~ (^|/)deploy/images/[^/]+/requirements\.txt$ ]] \
  || [[ "$f" =~ (^|/)deploy/config/trino/rules\.json$ ]]; then
  echo "Generated file: edit the source (pyproject.toml / Chart.yaml / requirements.in / governance/rules.py) and regenerate. See CLAUDE.md Gotchas." >&2
  exit 2
fi
