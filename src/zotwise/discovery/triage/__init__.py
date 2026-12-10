"""Triage of candidates above the bar: inputs, checks, the subscription and Batch
API routes, the fallback, the trial and title-only monitoring.

The command's names are loaded on first use: the shared Batch API runner imports this package's key and
price modules, and an eager import of the command here would pull the whole ingest driver into that import.
"""

from typing import Any

__all__ = ["add_arguments", "triage_command", "triage_step", "triage_step_why", "trial_command"]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import command
        return getattr(command, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
