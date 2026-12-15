"""`zotwise logs status` and `zotwise logs slim`.

    zotwise logs status          # sizes and file counts by kind, and what slimming would save; read only
    zotwise logs slim            # what slimming would do, per kind; writes nothing
    zotwise logs slim --apply    # slims every transcript not yet slimmed; takes both locks
"""

import logging
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, TextIO, Tuple

from ..cli_args import command_parser, no_options, subcommand
from ..config import Config, ConfigError, load_config
from ..console import alert, item, progress, result, run_console, run_id_for, say
from ..lock import DISCOVERY, LIBRARY, LockHeld, held_by, lock_path, locks
from ..exit_codes import EXIT_LOCK
from .inventory import Kind, Tally, kinds, recent, size_text, tally
from .slim import measure, slim_file

logger = logging.getLogger(__name__)

STATUS_LINE = "the logs' sizes by kind and what slimming the transcripts would save, read only"
SLIM_LINE = "slim session transcripts (drop the tool output they hold); a dry run unless --apply"
# Triage sessions run under the discovery lock, every other transcript writer under the library lock.
UNDER_DISCOVERY = ("triage",)


def _row(t: Tally) -> str:
    files = len(t.kind.files)
    line = f"  {t.kind.label:<18} {size_text(t.size):>9}  {files:>6} file{'s' if files != 1 else ''}"
    if t.after is None:
        return line + ("  (never slimmed)" if t.kind.label == "ask eval" else "")
    if not t.unslimmed:
        return line + "  (slimmed)" if files else line
    return line + f"  ({t.unslimmed} not slimmed; slimming saves {size_text(t.saved)})"


def run_status(cfg: Config, out: TextIO) -> int:
    with progress(None, "reading the logs"):
        tallies = [tally(k) for k in kinds(cfg.data_dir)]
    total = sum(t.size for t in tallies)
    saved = sum(t.saved for t in tallies)
    files = sum(len(t.kind.files) for t in tallies)
    say(f"Logs under {cfg.data_dir}: {size_text(total)} in {files} files", out)
    for t in tallies:
        if t.kind.files:
            say(_row(t), out)
    unslimmed = sum(t.unslimmed for t in tallies)
    # Read only, so no run console: the last line is the one --quiet keeps.
    if unslimmed:
        say(f"Slimming {_n(unslimmed)} would save {size_text(saved)} "
               f"({size_text(total)} to {size_text(total - saved)}): zotwise logs slim --apply", out)
    else:
        say(f"Every transcript is slimmed; the logs hold {size_text(total)}.", out)
    return 0


@dataclass
class Plan:
    """Per kind: (transcripts, size before, size after) of those to slim, and the skipped with why."""

    todo: Dict[str, List[Tuple[str, int, int]]] = field(default_factory=dict)
    skipped: List[Tuple[str, str]] = field(default_factory=list)


def _plan(kinds_: List[Kind], skip_labels: Tuple[str, ...], now: float) -> Plan:
    plan = Plan()
    for kind in (k for k in kinds_ if k.transcripts):
        rows = plan.todo.setdefault(kind.label, [])
        for path in kind.files:
            try:
                got = measure(path)
            except OSError as exc:
                plan.skipped.append((str(path), f"unreadable: {type(exc).__name__}"))
                continue
            if not got.saved:
                continue
            if kind.label in skip_labels:
                plan.skipped.append((str(path), "its lock is held now"))
            elif recent(path, now):
                plan.skipped.append((str(path), "written in the last hour"))
            else:
                rows.append((str(path), got.before, got.after))
    return plan


def _n(count: int, noun: str = "transcript") -> str:
    return f"{count} {noun}{'' if count == 1 else 's'}"


def _end(text: str, out: TextIO) -> None:
    """The summary line: printed, and the one line --quiet keeps."""
    say(text, out)
    result(text, out)


def _plan_lines(plan: Plan, out: TextIO) -> Tuple[int, int, int]:
    n = before = after = 0
    for label, rows in plan.todo.items():
        if not rows:
            continue
        b, a = sum(r[1] for r in rows), sum(r[2] for r in rows)
        say(f"  {label:<18} {_n(len(rows)):>17}  {size_text(b)} to {size_text(a)}  "
            f"(saves {size_text(b - a)})", out)
        n, before, after = n + len(rows), before + b, after + a
    if plan.skipped:
        say(f"  skipped: {len(plan.skipped)} (written in the last hour or under a lock held now)", out)
        for path, why in plan.skipped:
            logger.info("skipped %s: %s", path, why)
    return n, before, after


def _held_labels(cfg: Config) -> Tuple[str, ...]:
    return UNDER_DISCOVERY if held_by(lock_path(cfg.data_dir, DISCOVERY)) else ()


def run_slim(cfg: Config, apply: bool, out: TextIO) -> int:
    with run_console(cfg.data_dir, run_id_for("logs-slim"), out):
        say("logs slim" + ("" if apply else " (dry run)"), out)
        if not apply:
            with progress(None, "reading the transcripts"):
                plan = _plan(kinds(cfg.data_dir), _held_labels(cfg), time.time())
            n, before, after = _plan_lines(plan, out)
            _end(f"Dry run: {_n(n)} would be slimmed, saving {size_text(before - after)}"
                   + ("; zotwise logs slim --apply slims them" if n else ""), out)
            return 0
        try:
            # Both locks: a run under either may be writing a transcript, and a lock found free at the start
            # could be taken while slimming. The dry run only reads, so it checks without taking.
            with locks(cfg.data_dir, (LIBRARY, DISCOVERY), "logs slim", lambda m: say(m, out)):
                return _apply(cfg, out)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK


def _apply(cfg: Config, out: TextIO) -> int:
    with progress(None, "reading the transcripts"):
        plan = _plan(kinds(cfg.data_dir), _held_labels(cfg), time.time())
    rows = [(label, r) for label, rs in plan.todo.items() for r in rs]
    slimmed = saved = failed = 0
    with progress(len(rows), "slimming") as bar:
        for label, (path, _, _) in rows:
            try:
                got = slim_file(Path(path))
            except OSError as exc:
                failed += 1
                item(f"failed {path}: {type(exc).__name__}: {exc}", out, problem=True)
                continue
            finally:
                bar.advance()
            slimmed, saved = slimmed + (got.saved > 0), saved + got.saved
    for label, rs in plan.todo.items():
        if rs:
            say(f"  {label:<18} {_n(len(rs)):>17}", out)
    _end(f"Slimmed {_n(slimmed)}, saved {size_text(saved)}"
           + (f"; {len(plan.skipped)} skipped (written in the last hour or under a lock held now)"
              if plan.skipped else "") + (f"; {failed} failed" if failed else ""), out)
    return 1 if failed else 0


def logs_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    sub = subcommand("zotwise logs", "the logs: their sizes, and slimming session transcripts", ("status", "slim"),
                     argv, ["zotwise logs status", "zotwise logs slim"])
    apply = False
    if sub == "status":
        no_options("zotwise logs status", STATUS_LINE, argv[1:], ["zotwise logs status"])
    else:
        p = command_parser("zotwise logs slim", SLIM_LINE, ["zotwise logs slim", "zotwise logs slim --apply"])
        p.add_argument("--apply", action="store_true",
                       help="slim them (takes the library and discovery locks); without it, only what would be slimmed is shown")
        apply = bool(p.parse_args(argv[1:]).apply)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    return run_status(cfg, out) if sub == "status" else run_slim(cfg, apply, out)
