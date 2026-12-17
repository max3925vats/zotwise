"""How a run or a control job ended, as one word every screen colours by, with a short why.

The four words: running, finished (including a run that had nothing to do), stopped (it ended partway and nothing
broke: a usage cap, a lock another run held, a signal, a stop by hand, a process that vanished with no end line)
and error (something broke). Each is read from what the run records, by the record's own shape: the weekly script's
end line and the step lines before it, the auto run's last `done:` / `stop:` / `end:` line, the discovery run's
outcome parts, a job's exit code. Never from words that happen to appear in an outcome: the auto run's "nothing
extracted (queue empty, or only held or failing papers left)" is a finished run, though it says "failing".
"""

import re
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK

__all__ = ["RESULTS", "auto_result", "discovery_result", "job_result", "weekly_result", "with_result"]

RESULTS = ("running", "finished", "stopped", "error")

Result = Tuple[str, str]

_STAMP = re.compile(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)? ")
_SIGNAL = re.compile(r"\b(SIG[A-Z]+)\b")
_EXITED = re.compile(r"zotwise exited (\d+)")
# A weekly step line: `2026-12-16 19:07:25 consolidate: stopped (zotwise consolidate exited 1; see its run log)`.
_STEP_STOPPED = re.compile(r"^(\w+): (?:stopped|partial) \((.*)\)\s*$")
WHY_MAX = 80


def _text(line: str) -> str:
    return _STAMP.sub("", line, count=1).strip()


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= WHY_MAX else text[:WHY_MAX - 3].rstrip() + "..."


def _cap_why(text: str) -> Optional[str]:
    """`weekly usage cap` or `5-hour usage cap` when the text is a usage threshold's message, else None. The
    messages come from one place (usage.py), so their shapes are fixed."""
    if "weekly cap reached" in text or re.search(r"weekly [\d.]+% >= ", text):
        return "weekly usage cap"
    if re.search(r"5-hour [\d.]+% >= ", text) or ("5-hour" in text and "no reset time" in text):
        return "5-hour usage cap"
    return None


def _code(code: int) -> Result:
    """A zotwise exit code as a result. 3 and 5 are stops that wait or give way, never breakage; a shell's
    128 + signal is a stop by that signal."""
    if code == EXIT_OK:
        return "finished", "exit 0"
    if code == EXIT_LIMIT:
        return "stopped", "usage cap (exit 3)"
    if code == EXIT_LOCK:
        return "stopped", "a lock another run held (exit 5)"
    if code > 128:
        return "stopped", f"stopped by a signal (exit {code})"
    # EXIT_STOP, EXIT_UNREACHABLE, EXIT_UNSET and any code zotwise does not use: something broke.
    return "error", f"exit {code}"


def job_result(running: bool, exit_code: Optional[int]) -> Result:
    """A control job: from its exit code; one that ended with none (killed before its wrapper could write it)
    reads stopped."""
    if running:
        return "running", "running"
    if exit_code is None:
        return "stopped", "ended without an exit code"
    return _code(exit_code)


def weekly_result(state: Optional[str], end: Optional[str], block: Sequence[str]) -> Result:
    """The weekly run's last block. `state` is the block's (running, unknown, stopped, ended), `end` its end
    line's outcome. The script's outcomes are `completed`, `stopped` (a step stopped; the first such step line
    says why), `stopped (SIGTERM)`, `<outcome>; stopped during the note by SIGTERM` and `failed` (the report could
    not be read)."""
    if state in ("running", "unknown"):
        return "running", "running" if state == "running" else "no end line yet"
    if state == "stopped" or not end:
        return "stopped", "no end line; its process is gone"
    if end == "completed":
        return "finished", "completed"
    signal = _SIGNAL.search(end)
    if end.startswith("stopped (SIG") or "stopped during the note by" in end:
        return "stopped", f"stopped by {signal.group(1)}" if signal else "stopped by a signal"
    if end == "stopped":
        for line in block:
            found = _STEP_STOPPED.match(_text(line))
            if found:
                # The step's why up to its first `; `: the rest points at a log the run's own Open log reaches.
                step, why = found.group(1), found.group(2).split("; ", 1)[0]
                return "stopped", _short(f"{step}: {_cap_why(why) or why}")
        return "stopped", "a step stopped"
    if end == "failed":
        return "error", "failed: the report could not be read"
    return "error", _short(end)


def auto_result(block: Sequence[str], live: bool) -> Result:
    """The auto run's newest block (scripts/auto_run.sh and scripts/auto_backlog.sh share its log). Its last line
    is `done: ...` (finished, nothing to do included), `stop: ...` (why it stopped, sorted by the line's own
    form) or `end: stopped (SIGTERM)`; with none of those the run is still going while `live`."""
    last = _text(block[-1]) if block else ""
    head, _, rest = last.partition(": ")
    if head == "done":
        return "finished", _done_why(rest)
    if head == "end":
        signal = _SIGNAL.search(rest)
        if rest.startswith("stopped"):
            return "stopped", f"stopped by {signal.group(1)}" if signal else "stopped"
        return "error", _short(rest)
    if head == "stop":
        return _stop(rest)
    if live:
        return "running", "running"
    return "stopped", "no end line; its process is gone"


def _done_why(rest: str) -> str:
    if rest.startswith("exit 0 and nothing extracted"):
        return "nothing extracted"
    if rest.startswith("exit 0 and no batch run"):
        return "nothing due"
    total = re.match(r"(--(?:usd-)?total \S+ reached)", rest)
    if total:
        return total.group(1)
    return _short(rest.split("; ", 1)[0])


def _stop(rest: str) -> Result:
    exited = _EXITED.search(rest)
    if "exit 0 but all" in rest and "batches failed" in rest:
        return "error", "every batch failed"
    if rest.startswith("the lock another zotwise run took"):
        return "stopped", "a lock another run held"
    if "usage limit" in rest or "the cap left no room" in rest:
        return "stopped", "usage limit"
    cap = _cap_why(rest)
    if cap:
        return "stopped", cap
    if exited:
        return _code(int(exited.group(1)))
    return "error", _short(rest)


def discovery_result(parts: Mapping[str, Any], live: bool) -> Result:
    """The discovery run from its outcome parts (discovery.outcome.run_outcome): the feeds part first, then the
    triage."""
    feeds = str(parts.get("feeds") or "")
    triage = str(parts.get("triage") or "")
    why = str(parts.get("why") or "")
    if feeds.startswith("failed"):
        return "error", "feeds failed"
    if feeds == "stopped":
        return "stopped", "stopped before the feeds finished"
    if feeds == "running" or triage in ("not started", "not finished"):
        return ("running", "feeds running" if feeds == "running" else "triage running") if live else \
            ("stopped", "stopped before the triage record")
    if triage == "stopped":
        if not why:
            return "stopped", "stopped before the triage record"
        return "stopped", _short(f"triage: {_cap_why(why) or why}")
    if triage == "skipped":
        return "finished", _short(f"triage skipped ({why})" if why else "triage skipped")
    if triage == "done":
        return "finished", "triage done"
    return "error", _short(f"triage {triage}" if triage else "no outcome recorded")


def with_result(entry: Dict[str, Any], result: Result) -> Dict[str, Any]:
    entry["result"], entry["result_why"] = result
    return entry
