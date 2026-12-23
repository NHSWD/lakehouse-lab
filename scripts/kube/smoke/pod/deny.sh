# prints `done` alone when every request is refused with 401
deny() {
  code=$(curl -s -o /dev/null -w '%{http_code}' -m 10 "$@") || true
  [ "$code" = 401 ] || echo "$* answered $code"
}
