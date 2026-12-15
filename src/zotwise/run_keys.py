"""The "Runs: route, input and parallelism" keys of config.toml.

Parsed here and merged into `Config` by `config.load_config`, so config.py keeps to its own keys. Every key is
optional; the defaults are one subscription session at a time.
"""

from pathlib import Path
from typing import Any, Dict, Optional, Tuple


ROUTES = ("subscription", "batch_api")
FALLBACKS = ("none", "batch_api")
ROUTE_KEYS = ("extract_route", "summary_route", "equations_route")
FALLBACK_KEYS = ("extract_fallback", "summary_fallback", "equations_fallback")
# Consolidate runs on the subscription only: one Batch API request would need about 974,000 input tokens and its
# parts depend on each other. A config.toml that still sets these loads, with a warning.
RETIRED_KEYS = ("consolidate_route", "consolidate_fallback")
# The models a step tries, in order, after its own model refuses. Each a list of "MODEL:EFFORT", empty by
# default: with an empty list nothing goes to another model.
REFUSAL_KEYS = ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models",
                "consolidate_refusal_models", "map_refusal_models")
# The steps whose refusal holds or marks are per model, not per model and effort.
PER_MODEL_KEYS = ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models")
KEYS = frozenset({*ROUTE_KEYS, *FALLBACK_KEYS, *RETIRED_KEYS, *REFUSAL_KEYS, "session_workers",
                  "session_timeout_minutes", "api_batch_max_wait_hours", "api_batch_poll_minutes", "check_workers"})

class RunKeyError(ValueError):
    """A Runs key with a bad value; config.load_config raises it as a ConfigError."""


DEFAULT_SESSION_WORKERS = 1
DEFAULT_SESSION_TIMEOUT_MINUTES = 45.0
DEFAULT_API_BATCH_MAX_WAIT_HOURS = 6.0
# How often a Batch API run asks whether its batch has ended.
DEFAULT_API_BATCH_POLL_MINUTES = 5
DEFAULT_CHECK_WORKERS = 0          # 0: the core count minus 1, at least 1


def _choice(raw: Dict[str, Any], key: str, path: Path, allowed: Tuple[str, ...], default: str) -> str:
    value = raw.get(key, default)
    if value not in allowed:
        raise RunKeyError(f"{path}: {key} {value!r} unknown; allowed: {', '.join(allowed)}")
    return str(value)


def _int(raw: Dict[str, Any], key: str, path: Path, default: int, least: int) -> int:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < least:
        raise RunKeyError(f"{path}: {key} must be a whole number of at least {least}")
    return value


def _workers(raw: Dict[str, Any], path: Path) -> int:
    """session_workers takes what --workers takes, so a config value never runs more sessions at once than the flag
    could ask for."""
    from .run_options import MAX_WORKERS
    value = raw.get("session_workers", DEFAULT_SESSION_WORKERS)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_WORKERS:
        raise RunKeyError(f"{path}: session_workers must be a whole number from 1 to {MAX_WORKERS}")
    return value


def _positive(raw: Dict[str, Any], key: str, path: Path, default: float) -> float:
    value = raw.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise RunKeyError(f"{path}: {key} must be a number above 0")
    return float(value)


def model_efforts(raw: Dict[str, Any], key: str, path: Path, efforts: Tuple[str, ...],
                  default: Tuple[str, ...] = ()) -> Tuple[Tuple[str, str], ...]:
    """A list of "MODEL:EFFORT" strings as (model, effort) pairs, in order, repeats dropped; an empty list is allowed.
    The format and checks of `triage_refusal_models` (config._model_efforts calls this)."""
    value = raw.get(key, list(default))
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise RunKeyError(f"{path}: {key} must be a list of non-empty strings")
    out = []
    for item in value:
        model, _, effort = item.strip().rpartition(":")
        if not model or effort not in efforts:
            raise RunKeyError(f"{path}: {key}: {item!r} is not MODEL:EFFORT with effort one of {', '.join(efforts)}")
        out.append((model, effort))
    return tuple(dict.fromkeys(out))


def refusal_lists(raw: Dict[str, Any], path: Path, efforts: Tuple[str, ...],
                  mains: Dict[str, Tuple[Optional[str], str]]) -> Dict[str, Any]:
    """The four refusal fallback lists. `mains` gives each key's step model and effort. A list naming the
    step's own model is an error naming the key: for ingest, summaries and equations at any effort (their
    refusal holds and marks are kept per model, so the entry would always be passed over), for consolidate at the
    same effort (it would only be refused again)."""
    out: Dict[str, Any] = {}
    for key in REFUSAL_KEYS:
        models = model_efforts(raw, key, path, efforts)
        main = mains.get(key)
        if main is not None and main[0] is not None:
            if key in PER_MODEL_KEYS and any(m == main[0] for m, _ in models):
                raise RunKeyError(f"{path}: {key} names {main[0]}, the step's own model; refusals are held or "
                                  f"marked per model, so that entry would always be passed over: list other models")
            if main in models:
                raise RunKeyError(f"{path}: {key} names {main[0]}:{main[1]}, the step's own model and effort; "
                                  f"list only other models (or efforts)")
        out[key] = models
    return out


def retired_warning(raw: Dict[str, Any], path: Path) -> Optional[str]:
    """The warning for retired keys still in config.toml (they load and are ignored), or None."""
    retired = [k for k in RETIRED_KEYS if k in raw]
    if not retired:
        return None
    return f"{path}: {' and '.join(retired)} ignored: consolidate runs on the subscription only"


def run_keys(raw: Dict[str, Any], path: Path) -> Dict[str, Any]:
    """The Runs keys as Config fields, each checked (the refusal lists apart: `refusal_lists`)."""
    out: Dict[str, Any] = {k: _choice(raw, k, path, ROUTES, "subscription") for k in ROUTE_KEYS}
    out.update({k: _choice(raw, k, path, FALLBACKS, "none") for k in FALLBACK_KEYS})
    out["session_workers"] = _workers(raw, path)
    out["session_timeout_minutes"] = _positive(raw, "session_timeout_minutes", path, DEFAULT_SESSION_TIMEOUT_MINUTES)
    out["api_batch_max_wait_hours"] = _positive(raw, "api_batch_max_wait_hours", path,
                                                DEFAULT_API_BATCH_MAX_WAIT_HOURS)
    out["api_batch_poll_minutes"] = _int(raw, "api_batch_poll_minutes", path, DEFAULT_API_BATCH_POLL_MINUTES, 1)
    out["check_workers"] = _int(raw, "check_workers", path, DEFAULT_CHECK_WORKERS, 0)
    return out
