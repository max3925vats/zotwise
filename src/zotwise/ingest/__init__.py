"""Ingest driver: Zotero to extraction JSONs to rendered notes.

The names below are loaded on first use: the experiment, summaries and Batch API modules import parts of
this package, and an eager import of the driver here would close an import cycle through them.
"""

from typing import Any

__all__ = ["Options", "ingest_main", "run_claude", "run_ingest"]
_FROM = {"Options": "driver", "run_ingest": "driver", "ingest_main": "command", "run_claude": "extract"}


def __getattr__(name: str) -> Any:
    if name in _FROM:
        from importlib import import_module
        return getattr(import_module(f"{__name__}.{_FROM[name]}"), name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
