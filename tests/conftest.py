import os
import sys
from pathlib import Path

import pytest

import featureflags

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import labflipt  # noqa: E402


@pytest.fixture(autouse=True)
def _no_shell_port_overrides(monkeypatch):
    """Tests must not depend on PORT_<NAME> variables set in the shell that runs them."""
    for name in [n for n in os.environ if n.startswith("PORT_")]:
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _no_flipt(monkeypatch, tmp_path_factory):
    """No test reads a real cluster: there is no lab, so labflipt reads the files (subprocesses too). The three flags
    come from the env dict a test passes, else settings.toml; the tests about Flipt give their own."""
    monkeypatch.setenv("KUBECONFIG", os.devnull)
    monkeypatch.setenv("MINIKUBE_HOME", str(tmp_path_factory.getbasetemp() / "no-minikube"))
    monkeypatch.delenv("FLIPT_URL", raising=False)
    monkeypatch.setattr(labflipt, "fetch", lambda *a, **kw: labflipt.Reading("absent"))
    labflipt.forget()

    def forbidden(port):
        raise AssertionError("a test tried to port-forward to the Flipt of a real cluster")

    def read(env, namespace, flag, kind):
        value = (os.environ if env is None else env).get(flag, "")
        return value.lower() == "true" if kind is bool else value or "ollama"

    monkeypatch.setattr(labflipt, "connect", forbidden)
    monkeypatch.setattr(featureflags, "_read", read)


@pytest.fixture
def flipt(monkeypatch):
    """(group, flag) -> value, served as what an installed Flipt holds."""
    values: dict[tuple[str, str], str] = {}
    monkeypatch.setattr(labflipt, "reading", lambda *a: labflipt.Reading("ok", values))
    return values
