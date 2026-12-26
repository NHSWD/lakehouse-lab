"""Smoke checks: base.py holds the shared helpers, one module per profile."""

from .ai import AiSmoke
from .bi import BiSmoke
from .core import CoreSmoke
from .etl import EtlSmoke
from .governance import GovernanceSmoke
from .obs import ObsSmoke
from .security import SecuritySmoke
from .signout import SignOutSmoke


class Smoke(CoreSmoke, EtlSmoke, GovernanceSmoke, BiSmoke, AiSmoke, ObsSmoke, SecuritySmoke, SignOutSmoke):
    pass


__all__ = ["Smoke"]
