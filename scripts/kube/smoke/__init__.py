"""Smoke checks: base.py holds the shared helpers, one module per profile."""

from .ai import AiSmoke
from .bi import BiSmoke
from .core import CoreSmoke
from .etl import EtlSmoke
from .governance import GovernanceSmoke
from .obs import ObsSmoke
from .security import SecuritySmoke


class Smoke(CoreSmoke, EtlSmoke, GovernanceSmoke, BiSmoke, AiSmoke, ObsSmoke, SecuritySmoke):
    pass


__all__ = ["Smoke"]
