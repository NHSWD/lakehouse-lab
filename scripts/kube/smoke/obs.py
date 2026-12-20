"""Smoke checks of the obs profile."""

from __future__ import annotations

import base64
import time
import urllib.parse

from ..common import Refused, ns
from .base import SmokeBase


class ObsSmoke(SmokeBase):
    def obs(self) -> None:
        self.ready("obs")
        self.c.kubectl("-n", ns("obs"), "wait", "--for=condition=complete", "job/obs-db", "--timeout=60s")
        want = ["prometheus", "kubelet-cadvisor", "postgres", "dagster-exporter", "polaris", "seaweedfs"]
        if "governance" in self.profiles:
            want.append("trino")
        code = (
            "import json, time, urllib.parse as p, urllib.request as u\n"
            f"want = {want!r}\n"
            "def up():\n    d = json.load(u.urlopen('http://prometheus:9090/api/v1/targets', timeout=20))['data']['activeTargets']\n"  # noqa: E501
            "    return {t['labels']['job']: t['health'] for t in d}\n"
            "end = time.time() + 180\n"
            "while True:\n    got = up()\n    bad = [j for j in want if got.get(j) != 'up']\n"
            "    if not bad or time.time() > end:\n        break\n    time.sleep(10)\n"
            "assert not bad and set(got.values()) == {'up'}, (bad, got)\n"
            'for q in (\'sum(container_memory_working_set_bytes{namespace="lakehouse-obs",container!=""})\',\n'
            '          \'container_memory_working_set_bytes{namespace="lakehouse-core",pod=~"postgres-.*"}\',\n'
            "          'pg_up == 1'):\n"
            "    res = json.load(u.urlopen('http://prometheus:9090/api/v1/query?query=' + p.quote(q), timeout=20))['data']['result']\n"  # noqa: E501
            "    assert res and float(res[0]['value'][1]) > 0, (q, res)\n"
        )
        self.py("obs", "deploy/dagster-exporter", code)
        self.ok(f"Prometheus targets up ({', '.join(want)}), per-pod series from the kubelet, pg_up=1")
        self.exporter_sources()
        self.grafana()

    def exporter_sources(self) -> None:
        """/metrics answers even when a source cannot be read, so check each source the profiles provide."""
        for profile, source in (("etl", "dagster"), ("governance", "trino")):
            if profile not in self.profiles:
                continue
            query = urllib.parse.quote(f'lakehouse_exporter_up{{source="{source}"}} == 1')
            collect = f"from orchestration import exporter as e; e.collect_{source}()"
            argv = ["-n", ns("obs"), "exec", "deploy/dagster-exporter", "--", "python", "-c", collect]
            error = "lakehouse_exporter_up is 0; see its logs"
            for _ in range(24):
                if self.get_json(self.url("prometheus", f"/api/v1/query?query={query}"))["data"]["result"]:
                    try:
                        self.c.kubectl(*argv)
                        break
                    except Refused as e:
                        error = str(e)
                time.sleep(5)
            else:
                self.fail(f"dagster-exporter cannot read source {source}: {error}")
            self.ok(f"dagster-exporter reads source {source}")

    def grafana(self) -> None:
        token = base64.b64encode(f"admin:{self.env['GRAFANA_ADMIN_PASSWORD']}".encode()).decode()
        auth = {"Authorization": f"Basic {token}"}

        def api(path: str):
            return self.get_json(self.url("grafana", path), headers=auth)

        if api("/api/health").get("database") != "ok":
            self.fail("Grafana /api/health")
        if api("/api/datasources/uid/prometheus").get("type") != "prometheus":
            self.fail("Grafana has no provisioned Prometheus datasource")
        if api("/api/datasources/proxy/uid/prometheus/api/v1/query?query=up").get("status") != "success":
            self.fail("Grafana to Prometheus query")
        self.ok("Grafana answers and queries Prometheus through its datasource")
        for uid in ("containers", "query-engines", "dagster-health", "storage-catalog"):
            api(f"/api/dashboards/uid/{uid}")
        self.ok("the four Grafana dashboards are provisioned")
