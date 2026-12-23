# exits non-zero unless the server answers UNAUTHENTICATED both times; the token is cut from the URL, never printed

import os

from pyspark.sql import SparkSession

base = os.environ["SPARK_REMOTE"].split("/;")[0]
for label, url in (("no", base), ("a wrong", base + "/;authorization=Bearer%20wrong")):
    try:
        SparkSession.builder.remote(url).create().sql("SELECT 1").first()
    except Exception as e:
        if "UNAUTHENTICATED" not in str(e):
            raise
    else:
        raise SystemExit(f"Spark Connect answered a request with {label} token")
