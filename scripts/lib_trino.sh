# Sourced by the smoke scripts after `dc` and `fail` are defined and .env is loaded. Defines `trino "<sql>"`: the Trino CLI
# inside the container. With the governance profile Trino needs a login (ADR-0006 s3), so the CLI uses the svc-e2e service
# account over HTTPS with the verified certificate; without it, the plain HTTP port as before.
if dc exec -T trino cat /etc/trino/config.properties | grep -q 'authentication.type=oauth2'; then
  TRINO_AUTH=oauth2
  TRINO_TOKEN="$(curl -sf -d grant_type=client_credentials -d client_id=svc-e2e --data-urlencode "client_secret=${KEYCLOAK_SVC_E2E_SECRET:?}" \
    "http://localhost:${PORT_KEYCLOAK:?}/realms/${KEYCLOAK_REALM:?}/protocol/openid-connect/token" | sed -n 's/.*"access_token":"\([^"]*\)".*/\1/p')"
  [ -n "$TRINO_TOKEN" ] || fail "no svc-e2e token from Keycloak (is the governance profile healthy?)"
  trino() {
    dc exec -T -e TRINO_TOKEN="$TRINO_TOKEN" trino sh -c \
      'trino --server "https://trino:${TRINO_HTTPS_PORT}" --truststore-path /etc/trino/tls/trino.pem --access-token "$TRINO_TOKEN" --user service-account-svc-e2e --execute "$1"' sh "$1"
  }
else
  TRINO_AUTH=none
  trino() { dc exec -T trino trino --execute "$1"; }
fi
export TRINO_AUTH
