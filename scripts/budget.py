"""Memory budget table of deploy/budgets.toml (ADR-0002, ADR-0010 s7) as data for the demos.

The guard itself is `scripts/k8s.py budget` (static, every `[[combination]]`) and `make up` (live). The per-profile
figures are the namespace quotas (`limits.memory`). Stdlib only.
"""

from __future__ import annotations

import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

import labflipt  # noqa: E402

DEFAULT_BUDGETS = ROOT / "deploy" / "budgets.toml"
GIB = 2**30


class UsageError(Exception):
    pass


@dataclass(frozen=True)
class Table:
    profiles: dict[str, float]  # per-profile budget in GiB (the namespace quota), in ADR order
    combinations: list[tuple[str, list[str]]] = field(default_factory=list)


@dataclass
class Report:
    profiles: list[str]
    per_service: dict[str, tuple[str, int, int]]  # service -> (profile, memory limit bytes, replicas)
    errors: list[str]
    limit_bytes: int  # the sum of the quotas of `profiles`
    table: Table

    @property
    def per_profile(self) -> dict[str, int]:
        out = dict.fromkeys(self.profiles, 0)
        for prof, b, n in self.per_service.values():
            out[prof] = out.get(prof, 0) + b * n
        return out

    @property
    def total(self) -> int:
        return sum(b * n for _, b, n in self.per_service.values())

    @property
    def ok(self) -> bool:
        return not self.errors and self.total <= self.limit_bytes


def load_table(path: Path = DEFAULT_BUDGETS) -> Table:
    """The table of `path`; the repository's own one with what Flipt holds (ADR-0018)."""
    try:
        if path == DEFAULT_BUDGETS:
            data = labflipt.budgets(ROOT)
        else:
            with open(path, "rb") as f:
                data = tomllib.load(f)
    except OSError as e:
        raise UsageError(f"cannot read budget table {path}: {e}") from e
    except ValueError as e:
        raise UsageError(f"invalid budget table {path}: {e}") from e
    try:
        profiles = {str(k): float(v) for k, v in data["profiles"].items()}
        combos = [(str(c["name"]), [str(p) for p in c["profiles"]]) for c in data.get("combination", [])]
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise UsageError(f"malformed budget table {path}: {e!r}") from e
    return Table(profiles, combos)
