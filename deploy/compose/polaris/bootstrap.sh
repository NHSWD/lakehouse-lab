#!/bin/sh
# Realm bootstrap (the admin tool already exits 0 on an already bootstrapped realm: verified on 1.9.1). The wrapper exists
# because the tool logs its own command line including the root secret; the secret is masked in the output here.
out=$(/opt/jboss/container/java/run/run-java.sh bootstrap -r POLARIS \
  -c "POLARIS,${POLARIS_ROOT_CLIENT_ID},${POLARIS_ROOT_CLIENT_SECRET}" 2>&1)
rc=$?
echo "$out" | sed "s/${POLARIS_ROOT_CLIENT_SECRET}/***/g"
if [ "$rc" -ne 0 ] && echo "$out" | grep -qi "already bootstrapped"; then
  echo "realm already bootstrapped: nothing to do"
  exit 0
fi
exit "$rc"
