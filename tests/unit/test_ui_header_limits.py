"""Browsers send the cookies of every UI on localhost to each of them, so servers need a 32 KiB header limit."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_spark_ui_accepts_large_cookies() -> None:
    assert "\nspark.ui.requestHeaderSize 32k\n" in (ROOT / "deploy/config/spark/entrypoint.sh").read_text()


def test_cube_accepts_large_cookies() -> None:
    values = (ROOT / "deploy/k8s/bi/values.yaml").read_text()
    assert "{name: NODE_OPTIONS, value: --max-http-header-size=32768}" in values
