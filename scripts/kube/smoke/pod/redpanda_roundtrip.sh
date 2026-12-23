# $1 is a topic of this run; prints the record that was produced and consumed again
k() { rpk -X brokers="$KAFKA_BROKERS" "$@"; }
k topic create "$1" -p 3 >/dev/null &&
  printf 'ping\n' | k topic produce "$1" >/dev/null &&
  k topic consume "$1" -n 1 -o start -f '%v'
k topic delete "$1" >/dev/null
