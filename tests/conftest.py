import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import labflipt  # noqa: E402


@pytest.fixture(autouse=True)
def _no_shell_port_overrides(monkeypatch):
    """Tests must not depend on PORT_<NAME> variables set in the shell that runs them."""
    for name in [n for n in os.environ if n.startswith("PORT_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _no_flipt(monkeypatch):
    """No test reads the Flipt of a running cluster; the ones about Flipt give labflipt their own."""
    monkeypatch.setenv("FLIPT", "off")
    monkeypatch.delenv("FLIPT_URL", raising=False)

    def forbidden(port):
        raise AssertionError("a test tried to port-forward to the Flipt of a real cluster")

    monkeypatch.setattr(labflipt, "connect", forbidden)
