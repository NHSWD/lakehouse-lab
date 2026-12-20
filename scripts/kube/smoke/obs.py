"""Smoke checks of the obs profile."""

from __future__ import annotations

from ..common import ns
from .base import SmokeBase


class ObsSmoke(SmokeBase):
    def obs(self) -> None:
        self.ready("obs")
        self.c.kubectl("-n", ns("obs"), "wait", "--for=condition=complete", "job/obs-db", "--timeout=60s")
        want = ["prometheus", "kubelet-cadvisor", "postgres", "dagster-exporter", "polaris", "seaweedfs"]
        if "governance" in self.profiles:
            want.append("trino")
        code = (
            "import base64, json, os, time, urllib.request as u\n"
            f"want = {want!r}\n"
            "def up():\n    d = json.load(u.urlopen('http://prometheus:9090/api/v1/targets', timeout=20))['data']['activeTargets']\n"  # noqa: E501
            "    return {t['labels']['job']: t['health'] for t in d}\n"
            "end = time.time() + 180\n"
            "while True:\n    got = up()\n    bad = [j for j in want if got.get(j) != 'up']\n"
            "    if not bad or time.time() > end:\n        break\n    time.sleep(10)\n"
            "assert not bad, (bad, got)\n"
            "tok = base64.b64encode(('admin:' + os.environ['GRAFANA_ADMIN_PASSWORD']).encode()).decode()\n"
            "r = u.Request('http://grafana:3000/api/search?type=dash-db', headers={'Authorization': 'Basic ' + tok})\n"
            "titles = [x['title'] for x in json.load(u.urlopen(r, timeout=20))]\n"
            "assert len(titles) == 4, titles\n"
            'q = \'sum(container_memory_working_set_bytes{namespace="lakehouse-obs",container!=""})\'\n'
            "res = json.load(u.urlopen('http://prometheus:9090/api/v1/query?query=' + u.quote(q), timeout=20))['data']['result']\n"  # noqa: E501
            "assert res and float(res[0]['value'][1]) > 0, res\n"
        )
        self.py("obs", "deploy/dagster-exporter", code)
        self.ok(f"Prometheus targets up ({', '.join(want)}), 4 Grafana dashboards, per-pod series from the kubelet")
