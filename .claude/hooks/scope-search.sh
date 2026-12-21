#!/usr/bin/env bash
# Deny Grep/Glob aimed at generated or vendored dirs, or with no path scope.
command -v jq >/dev/null || exit 0  # fail open if jq is missing
in=$(cat)
p=$(jq -r '.tool_input.path // ""' <<<"$in")
if [[ "$p" =~ (^|/)(\.venv|build|\.git|\.ruff_cache|\.pytest_cache)(/|$) ]] \
  || [[ "$p" =~ (^|/)transform/(target|logs)(/|$) ]] \
  || [[ "$p" =~ (^|/)uv\.lock$ ]] \
  || [[ -z "$p" || "$p" == "." ]]; then
  echo "Scope Grep/Glob with an explicit path to one directory outside .venv, build, .git, transform/target, transform/logs and caches (see CLAUDE.md Navigation)." >&2
  exit 2
fi
