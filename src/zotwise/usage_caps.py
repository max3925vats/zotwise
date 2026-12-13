"""The `[usage]` table of config.toml: usage caps per model task.

`[usage]` holds the defaults every task inherits (`five_hour_max`, `weekly_max`, `max_wait_hours`); a sub-table per
task (`[usage.ingest]`, `[usage.summaries]`, ...) overrides any of the three for that task only. `caps_for(cfg, task)`
is the one reader: the session runner, the scripts (through scripts/auto_usage.py) and the weekly and Sunday runs all
take a task's caps from it.

The older cap keys still work, with one warning each naming the new place: `[weekly_run] five_hour_max` and
`weekly_max` stand in for the `[usage]` defaults, `ask_five_hour_max` and `ask_weekly_max` for `[usage.ask_eval]`.
When both an old and a new key are set, the new one wins and the warning says so.
"""

from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

__all__ = ["BUILT_IN", "BUILT_IN_SOURCE", "CAP_KEYS", "TASKS", "Caps", "UsageError", "UsageTable", "caps_for", "parse_usage"]

# The tasks that start subscription sessions, each with its own optional sub-table.
TASKS = ("ingest", "summaries", "equations", "consolidate", "triage", "ask_eval", "experiment", "map")
CAP_KEYS = ("five_hour_max", "weekly_max", "max_wait_hours")
# 60 weekly leaves the rest of the week's usage for the user's own Claude use; 6 hours covers one 5-hour window
# and its margin.
BUILT_IN: Dict[str, float] = {"five_hour_max": 90.0, "weekly_max": 60.0, "max_wait_hours": 6.0}
BUILT_IN_SOURCE = "built-in"
# The older cap keys and where each now lives: (old location, old key, new table, new key).
_LEGACY = (("[weekly_run]", "five_hour_max", "[usage]", "five_hour_max"),
           ("[weekly_run]", "weekly_max", "[usage]", "weekly_max"),
           ("", "ask_five_hour_max", "[usage.ask_eval]", "five_hour_max"),
           ("", "ask_weekly_max", "[usage.ask_eval]", "weekly_max"))

# A key's value and where it came from, e.g. (95.0, "[usage.ingest]").
Sourced = Tuple[float, str]


class UsageError(ValueError):
    """A `[usage]` value, key or sub-table is malformed or unknown."""


@dataclass(frozen=True)
class Caps:
    """One task's caps for one run, and where each came from (a flag, a task table, `[usage]`, an old key, or
    built-in)."""

    task: str
    five_hour_max: float = BUILT_IN["five_hour_max"]
    weekly_max: float = BUILT_IN["weekly_max"]
    max_wait_hours: float = BUILT_IN["max_wait_hours"]
    five_hour_source: str = BUILT_IN_SOURCE
    weekly_source: str = BUILT_IN_SOURCE
    max_wait_source: str = BUILT_IN_SOURCE

    def with_flags(self, five_hour_max: Optional[float] = None, weekly_max: Optional[float] = None,
                   max_wait_hours: Optional[float] = None) -> "Caps":
        """The caps with this run's options over them (`--five-hour-max`, `--weekly-max`, `--max-wait`)."""
        out = self
        if five_hour_max is not None:
            out = replace(out, five_hour_max=float(five_hour_max), five_hour_source="--five-hour-max")
        if weekly_max is not None:
            out = replace(out, weekly_max=float(weekly_max), weekly_source="--weekly-max")
        if max_wait_hours is not None:
            out = replace(out, max_wait_hours=float(max_wait_hours), max_wait_source="--max-wait")
        return out

    @property
    def off(self) -> bool:
        """Both at 100: the check is off for this run (`--five-hour-max 100 --weekly-max 100`)."""
        return self.five_hour_max >= 100 and self.weekly_max >= 100

    def describe(self) -> str:
        """One line: each cap and its source, as `--check` and the dry runs print it."""
        return (f"5-hour max {self.five_hour_max:g}% ({self.five_hour_source}), weekly max {self.weekly_max:g}% "
                f"({self.weekly_source}), max wait {self.max_wait_hours:g} h ({self.max_wait_source})")


@dataclass(frozen=True)
class UsageTable:
    """The parsed `[usage]` table: the defaults, each task's overrides, and the warnings about old keys."""

    defaults: Tuple[Tuple[str, Sourced], ...] = ()
    tasks: Tuple[Tuple[str, Tuple[Tuple[str, Sourced], ...]], ...] = ()
    warnings: Tuple[str, ...] = ()

    def caps(self, task: str) -> Caps:
        if task not in TASKS:
            raise UsageError(f"unknown usage task {task!r}; the tasks are {', '.join(TASKS)}")
        merged: Dict[str, Sourced] = {k: (v, BUILT_IN_SOURCE) for k, v in BUILT_IN.items()}
        merged.update(dict(self.defaults))
        merged.update(dict(dict(self.tasks).get(task, ())))
        return Caps(task=task, five_hour_max=merged["five_hour_max"][0], weekly_max=merged["weekly_max"][0],
                    max_wait_hours=merged["max_wait_hours"][0], five_hour_source=merged["five_hour_max"][1],
                    weekly_source=merged["weekly_max"][1], max_wait_source=merged["max_wait_hours"][1])


def caps_for(cfg: Any, task: str) -> Caps:
    """The task's caps from config (`cfg.usage`); a config object without the table gets the built-in ones."""
    table = getattr(cfg, "usage", None)
    return (table if isinstance(table, UsageTable) else UsageTable()).caps(task)


def _value(table: str, key: str, value: Any) -> float:
    """A checked cap: a percent from 0 to 100, or for `max_wait_hours` a number of hours from 0."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise UsageError(f"{table} {key} must be a number, got {value!r}")
    if key == "max_wait_hours":
        if value < 0:
            raise UsageError(f"{table} max_wait_hours must be 0 or more, got {value!r}")
    elif not 0 <= value <= 100:
        raise UsageError(f"{table} {key} must be a percent from 0 to 100, got {value!r}")
    return float(value)


def _keys(table: str, raw: Dict[str, Any], allowed: Tuple[str, ...]) -> Dict[str, Sourced]:
    unknown = sorted(set(raw) - set(allowed))
    if unknown:
        raise UsageError(f"unknown key(s) in {table}: {', '.join(unknown)}; the keys are {', '.join(allowed)}")
    return {k: (_value(table, k, raw[k]), table) for k in CAP_KEYS if k in raw}


def _legacy_value(old_where: str, old_key: str, value: Any) -> Optional[float]:
    """An old key's value, None when empty (`ask_*_max = ""` was the old way to leave it unset)."""
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    return _value(old_where or "config.toml", old_key, value)


def parse_usage(raw: Dict[str, Any], path: Path) -> UsageTable:
    """`[usage]` from the whole config dict, with the old keys mapped in (see the module docstring).

    Raises:
        UsageError: On an unknown sub-table or key, or a malformed value, naming it.
    """
    usage = raw.get("usage", {})
    if not isinstance(usage, dict):
        raise UsageError(f"{path}: usage must be a table ([usage])")
    unknown = sorted(k for k in usage if k not in CAP_KEYS and k not in TASKS)
    if unknown:
        raise UsageError(f"{path}: unknown key(s) or sub-table(s) in [usage]: {', '.join(unknown)}; the keys are "
                         f"{', '.join(CAP_KEYS)} and the sub-tables {', '.join(f'[usage.{t}]' for t in TASKS)}")
    try:
        defaults = _keys("[usage]", {k: v for k, v in usage.items() if k in CAP_KEYS}, CAP_KEYS)
        tasks: Dict[str, Dict[str, Sourced]] = {}
        for task in TASKS:
            if task not in usage:
                continue
            if not isinstance(usage[task], dict):
                raise UsageError(f"usage.{task} must be a table ([usage.{task}])")
            tasks[task] = _keys(f"[usage.{task}]", usage[task], CAP_KEYS)
        weekly_raw = raw.get("weekly_run")
        weekly: Dict[str, Any] = weekly_raw if isinstance(weekly_raw, dict) else {}
        warnings = []
        for old_where, old_key, new_table, new_key in _LEGACY:
            source = weekly if old_where == "[weekly_run]" else raw
            old = _legacy_value(old_where, old_key, source.get(old_key))
            if old is None:
                continue
            target = defaults if new_table == "[usage]" else tasks.setdefault("ask_eval", {})
            named = f"{old_where} {old_key}".strip()
            if new_key in target:
                warnings.append(f"config.toml: {named} is set, and so is {new_key} in {new_table}, which wins; "
                                f"remove {named}")
                continue
            target[new_key] = (old, named)
            warnings.append(f"config.toml: {named} has moved to {new_key} in {new_table}; it is used there "
                            f"until you move it")
    except UsageError as exc:
        raise UsageError(f"{path}: {exc}") from None
    return UsageTable(defaults=tuple(defaults.items()),
                      tasks=tuple((t, tuple(v.items())) for t, v in tasks.items()), warnings=tuple(warnings))
