#!/bin/sh
# Renders the S3 identities file from S3_ACCESS_KEY/S3_SECRET_KEY into a tmpfs, then starts the image entrypoint.
set -eu
: "${S3_ACCESS_KEY:?}" "${S3_SECRET_KEY:?}" "${SEAWEEDFS_MASTER_PORT:?}" "${SEAWEEDFS_VOLUME_PORT:?}" "${SEAWEEDFS_FILER_PORT:?}" "${SEAWEEDFS_S3_PORT:?}" "${SEAWEEDFS_METRICS_PORT:?}"
umask 077
cat > /run/s3/s3.json <<JSON
{"identities":[{"name":"lakehouse","credentials":[{"accessKey":"${S3_ACCESS_KEY}","secretKey":"${S3_SECRET_KEY}"}],"actions":["Admin","Read","Write","List","Tagging"]}]}
JSON
chown seaweed:seaweed /run/s3/s3.json
exec /entrypoint.sh server -ip=seaweedfs -ip.bind=0.0.0.0 \
  -master.port="$SEAWEEDFS_MASTER_PORT" -volume.port="$SEAWEEDFS_VOLUME_PORT" -filer.port="$SEAWEEDFS_FILER_PORT" -s3.port="$SEAWEEDFS_S3_PORT" \
  -s3 -s3.config=/run/s3/s3.json -s3.port.iceberg=0 -s3.port.lance=0 -filer -metricsPort="$SEAWEEDFS_METRICS_PORT"
