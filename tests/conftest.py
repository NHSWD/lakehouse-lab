import os

import pytest


@pytest.fixture(autouse=True)
def _no_shell_port_overrides(monkeypatch):
    """Tests must not depend on PORT_<NAME> variables set in the shell that runs them."""
    for name in [n for n in os.environ if n.startswith("PORT_")]:
        monkeypatch.delenv(name)
