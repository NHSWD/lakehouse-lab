#!/bin/sh
# Renders the S3 identities file from S3_ACCESS_KEY/S3_SECRET_KEY into a tmpfs, then starts the image entrypoint.
set -eu
: "${S3_ACCESS_KEY:?}" "${S3_SECRET_KEY:?}"
umask 077
cat > /run/s3/s3.json <<JSON
{"identities":[{"name":"lakehouse","credentials":[{"accessKey":"${S3_ACCESS_KEY}","secretKey":"${S3_SECRET_KEY}"}],"actions":["Admin","Read","Write","List","Tagging"]}]}
JSON
chown seaweed:seaweed /run/s3/s3.json
exec /entrypoint.sh server -ip=seaweedfs -ip.bind=0.0.0.0 \
  -s3 -s3.config=/run/s3/s3.json -s3.port.iceberg=0 -s3.port.lance=0 -filer
