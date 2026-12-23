import urllib.request

for url in ("http://cube:4000/readyz", "http://localhost:8088/health"):
    assert urllib.request.urlopen(url, timeout=20).status == 200, url
