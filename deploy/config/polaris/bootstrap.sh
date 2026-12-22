#!/bin/sh
# Realm bootstrap. The admin tool already exits 0 on an already bootstrapped realm (verified on 1.9.1), so there is no retry
# or error-text matching here. The secret is masked in the output and the tool's exit code is preserved. The jar is started
# directly: the image's run-java.sh logs the command line through `echo -e`, which rewrites backslashes in the secret so it
# cannot be matched. Masking is literal (quoted shell patterns), so any character is safe.
secret="${POLARIS_ROOT_CLIENT_SECRET:?}"
mask() {
  while IFS= read -r line || [ -n "$line" ]; do
    out=
    while :; do
      case $line in
        *"$secret"*) out="$out${line%%"$secret"*}***"; line=${line#*"$secret"} ;;
        *) break ;;
      esac
    done
    printf '%s\n' "$out$line"
  done
}
# The credentials reach the tool in a private file (YAML, written by shell builtins), never as an argument.
quoted() { printf '%s' "$1" | sed 's/[\\"]/\\&/g'; }
umask 077
rc_file=$(mktemp)
credentials=$(mktemp)
trap 'rm -f "$rc_file" "$credentials"' EXIT
printf '"%s": {"client-id": "%s", "client-secret": "%s"}\n' "$(quoted "${POLARIS_REALM:?}")" \
  "$(quoted "${POLARIS_ROOT_CLIENT_ID:?}")" "$(quoted "$secret")" > "$credentials"
# shellcheck disable=SC2086  # JAVA_OPTS_APPEND is a list of flags
{ java ${JAVA_OPTS_APPEND:-} -jar /deployments/polaris-admin-tool.jar bootstrap -f "$credentials" 2>&1
  echo $? > "$rc_file"; } \
  | mask
exit "$(cat "$rc_file")"
