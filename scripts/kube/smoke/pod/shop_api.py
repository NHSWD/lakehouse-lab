import json
import os
import time
import urllib.error
import urllib.request

base = os.environ["SHOP_API_URL"]


def total(e):
    for _ in range(3):  # the shop API answers 429 on every Nth request
        try:
            return json.load(urllib.request.urlopen(f"{base}/{e}?page_size=1", timeout=10))["total"]
        except urllib.error.HTTPError as err:
            if err.code != 429:
                raise
            time.sleep(int(err.headers.get("Retry-After", "1")))
    raise SystemExit(f"{e}: still 429")


for e, want in (("customers", 2020), ("products", 505)):
    t = total(e)
    assert t == want, (e, t)
