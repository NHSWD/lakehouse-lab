#!/bin/sh
# Realm bootstrap. The admin tool already exits 0 on an already bootstrapped realm (verified on 1.9.1), so there is no retry
# or error-text matching here. The wrapper exists because the tool logs its own command line including the root secret;
# the secret is masked in the output, and the tool's exit code is preserved.
rc_file=$(mktemp)
{ /opt/jboss/container/java/run/run-java.sh bootstrap -r "${POLARIS_REALM:?}" \
    -c "${POLARIS_REALM},${POLARIS_ROOT_CLIENT_ID},${POLARIS_ROOT_CLIENT_SECRET}" 2>&1; echo $? > "$rc_file"; } \
  | sed "s/${POLARIS_ROOT_CLIENT_SECRET}/***/g"
exit "$(cat "$rc_file")"
