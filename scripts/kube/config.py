"""scripts/labconfig.py for the modules of this package, however the package itself was imported."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import labconfig  # noqa: E402

__all__ = ["labconfig"]
