# Spark Connect server (ADR-0003 s2, s5). All JARs are baked in (nothing is downloaded at start), pinned by SHA-256.
# AWS SDK: iceberg-aws-bundle already contains the SDK (2.54.17) and the S3 analytics accelerator. S3A (`landing` reads)
# only needs two modules on top (transfer manager, Apache 4 HTTP client), at that same SDK version; the full SDK bundle that
# hadoop-aws declares (2.29.52) would put two SDK versions on one classpath.
FROM apache/spark:4.1.4-scala2.13-java21-python3-ubuntu@sha256:847f91f8bb2f28d632064dfe632d423020f8fd60b27c7704c0e5bf5b0c6432c7

ARG MAVEN=https://repo1.maven.org/maven2
ADD --chmod=0644 --checksum=sha256:3123c3798af642dd537230923548e013ef41cc28b6626e5225808cf5670a0f82 \
    ${MAVEN}/org/apache/iceberg/iceberg-spark-runtime-4.1_2.13/1.12.0/iceberg-spark-runtime-4.1_2.13-1.12.0.jar /opt/spark/jars/
ADD --chmod=0644 --checksum=sha256:dd7e49ffa4ac9b215bed846581991259e3aec9bb2fa08d6cec029c46cd66d957 \
    ${MAVEN}/org/apache/iceberg/iceberg-aws-bundle/1.12.0/iceberg-aws-bundle-1.12.0.jar /opt/spark/jars/
# 3.4.2 = the Hadoop version bundled with Spark 4.1.4
ADD --chmod=0644 --checksum=sha256:d2d24e6b715b5656b9d238bf13b6682a07e2004dd36aad74a73aeb854319f4d9 \
    ${MAVEN}/org/apache/hadoop/hadoop-aws/3.4.2/hadoop-aws-3.4.2.jar /opt/spark/jars/
ADD --chmod=0644 --checksum=sha256:7bef0ea4efd5e0860bab63e08317040951edb51b72a5be734284c28b8324ab87 \
    ${MAVEN}/software/amazon/awssdk/s3-transfer-manager/2.54.17/s3-transfer-manager-2.54.17.jar /opt/spark/jars/
ADD --chmod=0644 --checksum=sha256:0b00ae3d55c3d1213ca47b5651dc4c2a0080fc9b6192dde3d53c3da6c1811bcb \
    ${MAVEN}/software/amazon/awssdk/apache-client/2.54.17/apache-client-2.54.17.jar /opt/spark/jars/
