#!/bin/sh
# Renders spark-defaults.conf from the container environment (the chart, from .env) into a tmpfs, then runs the Spark
# Connect server in the foreground. Secrets never appear on a command line or in an image (ADR-0003 s4). Tables use the
# credentials Polaris vends; the static key is for s3a (landing files and checkpoints) only (ADR-0014).
set -eu
umask 077
CAT="${POLARIS_CATALOG:?}"
POLARIS="${POLARIS_URL:?}"
S3="${S3_ENDPOINT:?}"
REGION="${S3_REGION:?}"
C="spark.sql.catalog.$CAT"
cat > "${SPARK_CONF_DIR:?}/spark-defaults.conf" <<CONF
spark.sql.extensions org.apache.iceberg.spark.extensions.IcebergSparkSessionExtensions
$C org.apache.iceberg.spark.SparkCatalog
$C.type rest
$C.uri $POLARIS/api/catalog
$C.warehouse $CAT
$C.rest.auth.type oauth2
$C.oauth2-server-uri $POLARIS/api/catalog/v1/oauth/tokens
$C.credential ${POLARIS_PIPELINE_CLIENT_ID:?}:${POLARIS_PIPELINE_CLIENT_SECRET:?}
$C.scope PRINCIPAL_ROLE:ALL
$C.io-impl org.apache.iceberg.aws.s3.S3FileIO
$C.s3.endpoint $S3
$C.s3.path-style-access true
$C.header.X-Iceberg-Access-Delegation vended-credentials
$C.client.region $REGION
spark.hadoop.fs.s3a.endpoint $S3
spark.hadoop.fs.s3a.endpoint.region $REGION
spark.hadoop.fs.s3a.path.style.access true
spark.hadoop.fs.s3a.aws.credentials.provider org.apache.hadoop.fs.s3a.SimpleAWSCredentialsProvider
spark.hadoop.fs.s3a.access.key ${S3_ACCESS_KEY:?}
spark.hadoop.fs.s3a.secret.key ${S3_SECRET_KEY:?}
spark.redaction.regex (?i)secret|password|token|credential|access[._-]?key
spark.ui.port ${SPARK_UI_PORT:?}
spark.ui.requestHeaderSize 32k
spark.connect.grpc.binding.port ${SPARK_CONNECT_PORT:?}
CONF
# driver heap 2g of the 3456 MiB limit (<= 70%, ADR-0002 s3); local mode, so the driver is the whole Spark JVM
exec /opt/spark/bin/spark-submit --class org.apache.spark.sql.connect.service.SparkConnectServer \
  --name spark-connect --master 'local[*]' --driver-memory 2g spark-internal
