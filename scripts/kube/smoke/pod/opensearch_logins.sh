# Runs in the OpenMetadata pod, the one listed caller of OpenSearch. The requests go to nc on stdin, so no password is
# in a process's arguments. Prints a status line per refused request, then the health answer with OpenMetadata's login.
user=$(printf %s "$ELASTICSEARCH_USER" | tr -d '"') # the chart puts quotes around it, for OpenMetadata's YAML
ask() { # METHOD PATH [PASSWORD]
  { printf '%s /%s HTTP/1.0\r\nHost: opensearch\r\nContent-Length: 0\r\n' "$1" "$2"
    [ -z "$3" ] ||
      printf 'Authorization: Basic %s\r\n' "$(printf '%s:%s' "$user" "$3" | base64 | tr -d '\n')"
    printf '\r\n'; sleep 2; } | nc opensearch 9200 # nginx drops the request if nc closes its side early
}
ask GET _cluster/health | head -n 1
ask GET _cat/indices wrong | head -n 1
ask POST smoke-refused/_doc | head -n 1
ask GET _cluster/health "$ELASTICSEARCH_PASSWORD" | tail -n 1
