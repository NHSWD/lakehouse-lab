# `ok` when the allowed port opens, the forbidden name resolves and connecting to it times out (a dropped packet; a
# refused connection or a DNS failure would not show that a policy did it)
timeout 5 bash -c "</dev/tcp/$1/$2" || { echo "allowed $1:$2 did not open"; exit 0; }
getent hosts "$3" >/dev/null || { echo "forbidden $3 does not resolve"; exit 0; }
timeout 5 bash -c "</dev/tcp/$3/$4"
rc=$?
[ $rc = 124 ] && echo ok || echo "forbidden $3:$4 was not dropped (exit $rc)"
