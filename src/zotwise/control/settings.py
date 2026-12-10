"""The `[control]` table of config.toml: how much one start from the app or a chat may take.

Each start of a model action must say how many papers, concepts, equations or candidates it takes, and that number
may not exceed the cap here. The defaults are the auto run's batch sizes, so one start is at most one ordinary
batch. A config.toml without the table gets the defaults.
"""

from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Dict

__all__ = ["CAP_KEYS", "ControlCaps", "ControlError", "parse_control"]

CAP_KEYS = ("max_papers", "max_concepts", "max_equations", "max_candidates")


class ControlError(ValueError):
    """A `[control]` value or key is malformed or unknown."""


@dataclass(frozen=True)
class ControlCaps:
    max_papers: int = 40
    max_concepts: int = 40
    max_equations: int = 80
    max_candidates: int = 200

    def as_dict(self) -> Dict[str, int]:
        return asdict(self)


def parse_control(raw: Any, path: Path) -> ControlCaps:
    """`[control]` from config.toml; absent is every default.

    Raises:
        ControlError: On an unknown key or a value that is not a whole number from 1 to 100000.
    """
    if raw is None:
        return ControlCaps()
    if not isinstance(raw, dict):
        raise ControlError(f"{path}: control must be a table ([control])")
    unknown = sorted(set(raw) - set(CAP_KEYS))
    if unknown:
        raise ControlError(f"{path}: unknown key(s) in [control]: {', '.join(unknown)}; the keys are "
                           f"{', '.join(CAP_KEYS)}")
    values: Dict[str, int] = {}
    for key, value in raw.items():
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 100000:
            raise ControlError(f"{path}: [control] {key} must be a whole number from 1 to 100000, got {value!r}")
        values[key] = value
    return ControlCaps(**values)
