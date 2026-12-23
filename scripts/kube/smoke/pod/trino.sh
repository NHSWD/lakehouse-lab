# The token comes on stdin and goes into a mode 0600 config file in memory: the CLI reads TRINO_CONFIG twice, so a
# pipe will not do, and `--access-token` or `env` would put the token in the process arguments. $1 is the SQL.
set -eu
f=$(mktemp /dev/shm/trino-XXXXXX)
trap 'rm -f "$f"' EXIT
cat >"$f"
TRINO_CONFIG="$f" trino --server "https://trino:${TRINO_HTTPS_PORT}" \
  --truststore-path /etc/trino/tls/trino.pem --user service-account-svc-e2e --execute "$1"
