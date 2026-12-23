import urllib.request

assert urllib.request.urlopen("http://localhost:8501/_stcore/health", timeout=10).status == 200
