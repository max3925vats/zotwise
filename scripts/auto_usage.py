"""Usage and run log readings for scripts/auto_run.sh. Standard library only.

    uv run python scripts/auto_usage.py decide --five-hour-max PCT --weekly-max PCT --max-wait HOURS
    uv run python scripts/auto_usage.py caps --task TASK
    uv run python scripts/auto_usage.py ran-ok --since ISO_UTC [--summaries]
    uv run python scripts/auto_usage.py summaries-run --since ISO_UTC [--kind equations]
    uv run python scripts/auto_usage.py groups FILE (--count | --names | --index N | --problems)
    uv run python scripts/auto_usage.py backlog-result --since UNIX_SECONDS
    uv run python scripts/auto_usage.py backlog-cap --total X --spent X [--per-run X]
    uv run python scripts/auto_usage.py ingest-window
    uv run python scripts/auto_usage.py workers [ZOTWISE ARGS ...]
    uv run python scripts/auto_usage.py route [--kind run|summaries|equations] [ZOTWISE ARGS ...]
    uv run python scripts/auto_usage.py fallback [ZOTWISE ARGS ...]
    uv run python scripts/auto_usage.py run-spend --since ISO_UTC [--kind run|summaries|equations]

Backlog: `backlog-result` prints the fields of the last
`backlog-triage-result: {json}` line in the newest `discovery-backlog-triage` run log written at or after --since
(with `--kind backfill`, the `backfill-triage-result:` line of the newest `discovery-backfill-triage` log)
(`found=0` when none). `backlog-cap` prints `action=run` and `cap=` (the per-run cap, from config's
`api_usd_cap_per_run` when not given, or what is left of --total if less), or `action=stop` once --spent
reaches --total. `ingest-window` prints `blocked=1` and `wait=` seconds while the weekly run's usage window is
kept free (from 30 minutes before the weekly run's start in config.toml's `[weekly_run]` to 12 hours after it, local
time), else `blocked=0`; both print `window=` (the window in words) and `ends=` (when the window now ending or next
ending ends).

`caps` prints the task's caps from config.toml's `[usage]` table as `key=value` lines, each with its
source (`five_hour_max=`, `five_hour_source=`, `weekly_max=`, `weekly_source=`, `max_wait_hours=`,
`max_wait_source=`); a warning about an old key goes to stderr. The scripts take their defaults from it.

`decide` prints shell-readable `key=value` lines: the reading (both windows' percent and reset time, the
status, the log it came from), then `action=` (run, wait, stop), `wait=` (seconds) and `message=`.
`ran-ok` prints how many papers ended ok in the newest run log line that started at or after --since; with
`--summaries`, how many concepts were in batches stored ok in the newest `summaries` line instead (for
summaries, the batch and the total count concepts).
`summaries-run` prints `key=value` lines from that same `summaries` line: `ok=` (concepts in batches stored
ok), `batches=`, `batches_ok=` and `refused=` (batches refused), all 0 with no such line. The script goes on
after a run with a batch stored or refused, ends after one with no batch, and stops after one whose batches
all failed. With `--kind equations` the same from the newest `equations`
line, `ok=` counting equations stored.

`groups` reads a groups file: one concept name per line, a blank line ends a
group, lines starting with `#` are comments, empty groups are skipped, groups numbered from 1. `--count` prints
how many groups; `--names` every name, one per line, for zotwise to check (`summaries --concepts ...
--parse-only`; names are resolved there only, never here); `--index N` the names of group N; `--problems` reads
that check's output on stdin and prints one `line N: ...` line per unknown name, or its last line when it names
none.

The reading is the last `rate_limit_event` in the newest log (*.log by modification time, any depth) under
the configured data_dir that contains one, so summaries and equations session logs count as extraction ones
do. A log with no event (a run log, the ask server's log, a run that started no session) is skipped, never read
as 0. A window whose `resetsAt` (Unix seconds) has passed reads 0; only when no log has an
event do both windows read 0, and the message says "no usage reading found". Malformed lines are skipped.
Nothing here writes anything.
"""

import argparse
import json
import math
import os
import sys
import time
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Run as `uv run --project <repo> python scripts/auto_usage.py`, so the package is importable (the reading and
# the decision live there, shared with the session runner).
from zotwise.usage import (  # noqa: F401  (the tests and older callers read these names here)
    OWN_LOG, RUN_LOGS, WAIT_MARGIN, WEEKLY_TYPES, _candidates, _number, data_dir, decide, last_event, local,
    newest_event, newest_log, reading, window)

from zotwise.usage_caps import TASKS, UsageError, parse_usage  # noqa: E402
from zotwise.config import DEFAULT_API_USD_CAP  # noqa: E402
from zotwise import subscription_only  # noqa: E402
from zotwise.weekly_settings import WeeklyRun, WeeklyRunError, parse_weekly_run  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


def caps(task: str, config: Optional[Path] = None) -> Dict[str, Any]:
    """The task's caps and where each came from, as the scripts' defaults. Warnings about the old keys
    go to stderr, once per call."""
    config = config or Path(os.environ.get("AUTO_RUN_CONFIG") or REPO_ROOT / "config.toml")
    with config.open("rb") as fh:
        table = parse_usage(tomllib.load(fh), config)
    for text in table.warnings:
        sys.stderr.write(f"warning: {text}\n")
    c = table.caps(task)
    return {"five_hour_max": f"{c.five_hour_max:g}", "five_hour_source": c.five_hour_source,
            "weekly_max": f"{c.weekly_max:g}", "weekly_source": c.weekly_source,
            "max_wait_hours": f"{c.max_wait_hours:g}", "max_wait_source": c.max_wait_source}


def _summaries_ok(event: Dict[str, Any]) -> int:
    """Concepts in batches stored ok; a line from before `concepts_ok` was logged counts its ok batches, so
    0 still means none stored."""
    value = event.get("concepts_ok", event.get("equations_ok", event.get("batches_ok", 0)))
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _count(value: Any) -> int:
    """A count logged as a number or as a list of entries (`refused` is a list of messages)."""
    if isinstance(value, list):
        return len(value)
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _newest(run_log: Path, since: str, kind: str) -> Optional[Dict[str, Any]]:
    """The newest line of type `kind` started at or after `since`, or None."""
    if not run_log.exists():
        return None
    found = None
    for line in run_log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        # ISO UTC stamps of one format compare correctly as strings.
        if isinstance(event, dict) and event.get("type") == kind and str(event.get("started") or "") >= since:
            found = event
    return found


def summaries_run(run_log: Path, since: str, kind: str = "summaries") -> Dict[str, int]:
    """Concepts stored ok, batches, batches stored ok and batches refused in the newest `summaries` line
    started at or after `since`; all 0 with none. A line from before `batches` was logged counts its ok
    batches as its batches, so it never reads as all failed. `fallback`: items the refusal fallback
    stored or marked refused, which shrink what is left as a stored or refused batch does; `batches_ok` keeps
    counting the run's own batches only."""
    event = _newest(run_log, since, kind)
    if event is None:
        return {"ok": 0, "batches": 0, "batches_ok": 0, "refused": 0, "fallback": 0}
    batches_ok, refused = _count(event.get("batches_ok")), _count(event.get("refused"))
    batches = _count(event["batches"]) if "batches" in event else batches_ok + refused
    return {"ok": _summaries_ok(event), "batches": batches, "batches_ok": batches_ok, "refused": refused,
            "fallback": fallback_settled(event)}


def fallback_settled(event: Dict[str, Any]) -> int:
    """Items a run's refusal fallback stored or marked refused (its `refusal_fallback` entries)."""
    entries = event.get("refusal_fallback")
    return sum(_count(x.get("ok")) + _count(x.get("refused")) for x in entries if isinstance(x, dict)) \
        if isinstance(entries, list) else 0


def ran_ok(run_log: Path, since: str, summaries: bool = False) -> int:
    """Papers ended ok (`outcomes.ok`, absent when none) in the newest run line started at or after `since`;
    with `summaries`, concepts in batches stored ok in the newest such `summaries` line."""
    if summaries:
        return summaries_run(run_log, since)["ok"]
    event = _newest(run_log, since, "run")
    outcomes = event.get("outcomes") if event else None
    return int(outcomes.get("ok", 0)) if isinstance(outcomes, dict) else 0


# What zotwise writes for a name that is not a qualifying concept (summaries/command.py, NAME_PROBLEM).
NAME_PROBLEM = "summaries: unknown concept"


def parse_groups(text: str) -> List[List[Tuple[int, str]]]:
    """The groups of a groups file, each a list of (line number, name), empty groups left out."""
    groups: List[List[Tuple[int, str]]] = [[]]
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            groups.append([])           # a blank line ends a group
        elif not line.startswith("#"):
            groups[-1].append((number, line))
    return [g for g in groups if g]


def name_problems(groups: List[List[Tuple[int, str]]], checked: str) -> List[str]:
    """zotwise's check output as `line N: 'name' why` lines (a name on several lines: its first), or its
    last line when it names no concept (a config or library error)."""
    first: Dict[str, int] = {}
    for group in groups:
        for number, name in group:
            first.setdefault(name, number)
    out = []
    for line in checked.splitlines():
        parts = line.split("\t")
        if len(parts) == 3 and parts[0] == NAME_PROBLEM:
            where = f"line {first[parts[1]]}" if parts[1] in first else "a line"
            out.append(f"{where}: {parts[1]!r} {parts[2]}")
    if not out:
        last = [x for x in checked.splitlines() if x.strip()]
        out.append(last[-1] if last else "zotwise refused the names without saying why")
    return out


def groups_main(path: Path, args: argparse.Namespace) -> int:
    try:
        groups = parse_groups(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError) as exc:
        sys.stderr.write(f"cannot read the groups file {path}: {exc}\n")
        return 1
    if args.count:
        sys.stdout.write(f"{len(groups)}\n")
    elif args.names:
        sys.stdout.write("".join(f"{name}\n" for group in groups for _, name in group))
    elif args.index is not None:
        if not 1 <= args.index <= len(groups):
            sys.stderr.write(f"no group {args.index}: the file has {len(groups)}\n")
            return 1
        sys.stdout.write("".join(f"{name}\n" for _, name in groups[args.index - 1]))
    else:
        sys.stdout.write("".join(f"{x}\n" for x in name_problems(groups, sys.stdin.read())))
    return 0


BACKLOG_PREFIX = "backlog-triage-result: "
BACKLOG_LOG = "discovery-backlog-triage"
# `discovery backfill triage` writes the same line under its own prefix, in its own run logs.
# A trial arm (`discovery triage-trial --variant V`) writes the same fields under its own prefix.
PREFIXES = {"backlog": BACKLOG_PREFIX, "backfill": "backfill-triage-result: ", "trial": "trial-triage-result: "}
LOGS = {"backlog": BACKLOG_LOG, "backfill": "discovery-backfill-triage", "trial": "discovery-triage-trial"}
# The per-run Batch API cap when config.toml sets none: zotwise's own default, so the scripts and a run typed by
# hand never disagree on it.
DEFAULT_USD_CAP = DEFAULT_API_USD_CAP


def backlog_result(runs_dir: Path, since: float, kind: str = "backlog") -> Dict[str, Any]:
    """The last result line of the newest backlog (or backfill) triage run log written at or after `since` (Unix
    seconds)."""
    prefix, name = PREFIXES[kind], LOGS[kind]
    logs = [p for p in runs_dir.glob(f"*{name}*.log") if p.stat().st_mtime >= since] if runs_dir.is_dir() else []
    for log in sorted(logs, key=lambda p: p.stat().st_mtime, reverse=True):
        # A run log line carries its time, level and logger before the message, so the prefix is looked
        # for anywhere in the line, not only at its start.
        lines = [x[x.index(prefix) + len(prefix):]
                 for x in log.read_text(encoding="utf-8", errors="replace").splitlines() if prefix in x]
        if not lines:
            continue
        try:
            data = json.loads(lines[-1])
        except ValueError:
            continue
        if isinstance(data, dict):
            return {"found": 1, **{k: ("" if v is None else v) for k, v in sorted(data.items())}}
    return {"found": 0}


def config_value(key: str, default: Any, config: Optional[Path] = None) -> Any:
    """One key of config.toml (AUTO_RUN_CONFIG in the tests), `default` when absent or unreadable."""
    config = config or Path(os.environ.get("AUTO_RUN_CONFIG") or REPO_ROOT / "config.toml")
    try:
        with config.open("rb") as fh:
            return tomllib.load(fh).get(key, default)
    except (OSError, tomllib.TOMLDecodeError):
        return default


def _option(argv: List[str], long: str, short: str) -> Optional[str]:
    """The value of a zotwise option in any spelling it accepts: `--route R`, `--route=R`, `-r R`, `-rR`."""
    for i, arg in enumerate(argv):
        if arg in (long, short) and i + 1 < len(argv):
            return argv[i + 1]
        if arg.startswith(long + "="):
            return arg.split("=", 1)[1]
        if arg.startswith(short) and len(arg) > len(short) and not arg.startswith("--"):
            return arg[len(short):]
    return None


def workers_from(argv: List[str], config: Optional[Path] = None) -> int:
    """The sessions at once a zotwise run will use: its --workers (-w), else session_workers, else 1."""
    value = _option(argv, "--workers", "-w")
    if value is not None and value.isdigit():
        return int(value)
    found = config_value("session_workers", 1, config)
    return found if isinstance(found, int) and not isinstance(found, bool) and found >= 1 else 1


ROUTES = ("subscription", "batch_api")
ROUTE_KEYS = {"run": "extract_route", "summaries": "summary_route", "equations": "equations_route"}


def route_from(argv: List[str], kind: str, config: Optional[Path] = None) -> str:
    """The route a zotwise run will take: its --route, else the kind's config key, else subscription.
    A run started without Batch API permission takes the subscription whatever either says, as zotwise does,
    so auto_run.sh never asks it for a dollar total it cannot spend. A typed route that is not one raises
    ValueError on either path, so a typo is refused rather than passed on as a route."""
    value = _option(argv, "--route", "-r")
    if value is not None and value not in ROUTES:
        raise ValueError(f"--route must be subscription or batch_api, got '{value}'")
    if subscription_only.active():
        return "subscription"
    if value is not None:
        return value
    found = config_value(ROUTE_KEYS.get(kind, "extract_route"), "subscription", config)
    return found if found in ROUTES else "subscription"


# Each command's refusal fallback list (empty by default: off).
FALLBACK_KEYS = {"ingest": "extract_refusal_models", "summaries": "summary_refusal_models",
                 "equations": "equations_refusal_models"}


def fallback_from(argv: List[str], config: Optional[Path] = None) -> str:
    """The refusal fallback list a zotwise run will use, as `--check` prints it: "off", the models, or
    "" for a command without one (discovery triage keeps its own list)."""
    key = FALLBACK_KEYS.get(argv[0]) if argv else None
    if key is None:
        return ""
    if "--no-fallback" in argv:
        return "off"
    found = config_value(key, [], config)
    names = [x.strip() for x in found if isinstance(x, str) and x.strip()] if isinstance(found, list) else []
    return ", ".join(names) or "off"


def run_spend(run_log: Path, since: str, kind: str = "run") -> float:
    """`usd_spent` of the newest line of `kind` started at or after `since` (0 when none): what a Batch API run cost."""
    event = _newest(run_log, since, kind)
    value = (event or {}).get("usd_spent", 0)
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def usd_cap_per_run(config: Optional[Path] = None) -> float:
    config = config or Path(os.environ.get("AUTO_RUN_CONFIG") or REPO_ROOT / "config.toml")
    try:
        with config.open("rb") as fh:
            value = tomllib.load(fh).get("api_usd_cap_per_run", DEFAULT_USD_CAP)
    except (OSError, tomllib.TOMLDecodeError):
        return DEFAULT_USD_CAP
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else DEFAULT_USD_CAP


def backlog_cap(per_run: float, total: float, spent: float) -> Dict[str, Any]:
    """The next invocation's --usd-cap under a --usd-total budget: min(per run, what is left)."""
    left = round(total - spent, 4)
    if left <= 0:
        return {"action": "stop", "cap": 0, "left": 0}
    return {"action": "run", "cap": round(min(per_run, left), 4), "left": left}


# The weekly run's usage window, kept free of backlog runs: from a little before its start (so a backlog batch
# started just before it does not take the fresh window) to well after (its extraction, consolidate, summaries
# and equations steps).
WINDOW_BEFORE_MIN = 30
WINDOW_AFTER_MIN = 12 * 60
_WEEK_MIN = 7 * 24 * 60
# Monday first, as datetime.weekday() counts.
_DAYS = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")


def weekly_start(config: Optional[Path] = None) -> Tuple[int, int, int]:
    """The weekly run's start from `[weekly_run]` as (weekday, Monday 0; hour; minute), read by the same parser
    load_config uses. Tuesday 18:30 when the table is absent or that parser refuses it (the weekly run itself
    never starts on a refused one)."""
    table = config_value("weekly_run", None, config)
    try:
        weekly = parse_weekly_run(table, config or Path("config.toml"))
    except WeeklyRunError:
        weekly = WeeklyRun()
    # The parser counts weekdays from Sunday 0 (launchd's); this module counts from Monday 0.
    return (weekly.weekday_number - 1) % 7, weekly.hour, weekly.minute


def _words(minute_of_week: int) -> str:
    m = minute_of_week % _WEEK_MIN
    return f"{(m % 1440) // 60:02d}:{m % 60:02d} {_DAYS[m // 1440]}"


def ingest_window(now: float, start: Optional[Tuple[int, int, int]] = None) -> Dict[str, Any]:
    """Whether `now` (local time) falls in the window kept free for the weekly run, and how long until it ends.

    The window can cross midnight or the end of Sunday: minutes are counted round the week, so it carries over."""
    day, hour, minute = start if start is not None else weekly_start()
    begin = (day * 1440 + hour * 60 + minute - WINDOW_BEFORE_MIN) % _WEEK_MIN
    length = WINDOW_BEFORE_MIN + WINDOW_AFTER_MIN
    t = datetime.fromtimestamp(now)
    here = t.weekday() * 1440 + t.hour * 60 + t.minute + (t.second + t.microsecond / 1e6) / 60
    into = (here - begin) % _WEEK_MIN
    span = f"{_words(begin)} to {_words(begin + length)}"
    blocked = into < length
    left = (length - into) if blocked else (_WEEK_MIN - into + length)
    ends = datetime.fromtimestamp(now + left * 60).replace(second=0, microsecond=0)
    return {"blocked": int(blocked), "wait": max(0, int(math.ceil(left * 60))) if blocked else 0,
            "window": span, "ends": f"{_DAYS[ends.weekday()]} {ends:%H:%M}"}


def _print(pairs: Dict[str, Any]) -> None:
    for key, value in pairs.items():
        # One line per value, so the shell can read each with a plain `while read`.
        sys.stdout.write(f"{key}={str(value).replace(chr(10), ' ')}\n")


def main(argv: List[str]) -> int:
    parser = argparse.ArgumentParser(prog="auto_usage.py")
    parser.add_argument("--data-dir", type=Path, help="default: data_dir from config.toml")
    parser.add_argument("--now", type=float, help="Unix seconds (tests)")
    sub = parser.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("decide")
    d.add_argument("--five-hour-max", type=float, required=True)
    d.add_argument("--weekly-max", type=float, required=True)
    d.add_argument("--max-wait", type=float, required=True, help="hours")
    cp = sub.add_parser("caps")
    cp.add_argument("--task", choices=TASKS, required=True)
    r = sub.add_parser("ran-ok")
    r.add_argument("--since", required=True, help="ISO UTC, e.g. 2026-10-21T10:00:00Z")
    r.add_argument("--summaries", action="store_true", help="read the newest summaries line, not a run line")
    sr = sub.add_parser("summaries-run")
    sr.add_argument("--since", required=True, help="ISO UTC, e.g. 2026-11-18T10:00:00Z")
    sr.add_argument("--kind", choices=("summaries", "equations"), default="summaries", help="which run log line")
    sub.add_parser("data-dir")
    wk = sub.add_parser("workers")
    wk.add_argument("lv", nargs=argparse.REMAINDER)
    rt = sub.add_parser("route")
    rt.add_argument("--kind", default="run")
    rt.add_argument("lv", nargs=argparse.REMAINDER)
    fb = sub.add_parser("fallback")
    fb.add_argument("lv", nargs=argparse.REMAINDER)
    rs = sub.add_parser("run-spend")
    rs.add_argument("--since", required=True)
    rs.add_argument("--kind", default="run")
    br = sub.add_parser("backlog-result")
    br.add_argument("--since", type=float, required=True, help="Unix seconds")
    br.add_argument("--kind", choices=tuple(PREFIXES), default="backlog", help="whose triage result line")
    bc = sub.add_parser("backlog-cap")
    bc.add_argument("--total", type=float, required=True)
    bc.add_argument("--spent", type=float, required=True)
    bc.add_argument("--per-run", type=float, help="default: api_usd_cap_per_run from config.toml "
                    f"[{DEFAULT_API_USD_CAP:g}]")
    sub.add_parser("ingest-window")
    g = sub.add_parser("groups")
    g.add_argument("file", type=Path)
    mode = g.add_mutually_exclusive_group(required=True)
    mode.add_argument("--count", action="store_true")
    mode.add_argument("--names", action="store_true")
    mode.add_argument("--index", type=int)
    mode.add_argument("--problems", action="store_true", help="zotwise's check output on stdin")
    args = parser.parse_args(argv)
    if args.cmd == "groups":
        return groups_main(args.file, args)     # needs no config
    if args.cmd == "backlog-cap":
        per_run = args.per_run if args.per_run is not None else usd_cap_per_run()
        _print(backlog_cap(per_run, args.total, args.spent))
        return 0
    if args.cmd == "caps":
        try:
            _print(caps(args.task))
        except (OSError, tomllib.TOMLDecodeError, UsageError) as exc:
            sys.stderr.write(f"cannot read the usage caps from config.toml: {exc}\n")
            return 1
        return 0
    if args.cmd == "ingest-window":
        _print(ingest_window(args.now if args.now is not None else time.time()))
        return 0
    try:
        root = args.data_dir or data_dir()
    except (OSError, tomllib.TOMLDecodeError) as exc:
        sys.stderr.write(f"cannot read data_dir from config.toml: {exc}\n")
        return 1
    now = args.now if args.now is not None else time.time()
    if args.cmd == "route":
        try:
            print(f"route={route_from(list(args.lv), args.kind)}")
        except ValueError as exc:
            sys.stderr.write(f"{exc}\n")
            return 2
        return 0
    if args.cmd == "fallback":
        print(f"fallback={fallback_from(list(args.lv))}")
        return 0
    if args.cmd == "workers":
        print(f"workers={workers_from(list(args.lv))}")
        return 0
    if args.cmd == "data-dir":
        sys.stdout.write(f"{root}\n")
        return 0
    if args.cmd == "ran-ok":
        sys.stdout.write(f"{ran_ok(root / 'run_log.jsonl', args.since, args.summaries)}\n")
        return 0
    if args.cmd == "run-spend":
        print(f"usd={run_spend(root / 'run_log.jsonl', args.since, args.kind)}")
        return 0
    if args.cmd == "backlog-result":
        _print(backlog_result(root / RUN_LOGS, args.since, args.kind))
        return 0
    if args.cmd == "summaries-run":
        _print(summaries_run(root / "run_log.jsonl", args.since, args.kind))
        return 0
    r_ = reading(root, now)
    _print({"five_hour_pct": r_["five_hour"]["pct"], "five_hour_resets": local(r_["five_hour"]["resets"]),
            "weekly_pct": r_["seven_day"]["pct"], "weekly_resets": local(r_["seven_day"]["resets"]),
            "status": r_["status"], "log": r_["log"],
            **decide(r_, args.five_hour_max, args.weekly_max, args.max_wait, now)})
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
