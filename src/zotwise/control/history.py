"""The History page's run list: the scheduled runs on top, then every other run, grouped by kind, newest first.

Every command keeps its own log in data/logs/runs/ (`<run id>-<command>.log`, `<run id>.log` for an ingest run),
so a command typed in a terminal and one the app started show alike. The run records in data/run_log.jsonl give
the outcome words where a command writes one; the auto run's log gives each batched run, one block per run; the
control jobs say which runs the app started, so a job shows once, as its command's own run. Read-only: nothing here
writes, locks or reaches past the data folder.

Reading is bounded so the status stays fast on a library with years of runs: the newest MAX_RUNS command runs and
batched runs of each group within MAX_DAYS, and only the head and tail of each log.
"""

import json
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import Config
from ..console import RUNS_DIR
from ..lock import DISCOVERY, HISTORY_DIR, LIBRARY, held_by, lock_path
from . import records, results

__all__ = ["GROUP_ORDER", "GROUP_TITLES", "MAX_DAYS", "MAX_RUNS", "left_out", "runs_history"]

# The newest runs kept per group, and how far back: a 30-second refresh never reads more than this many logs a
# group. Per group, so a month of hundreds of batched summaries runs does not push the consolidate runs out.
MAX_RUNS = 50
# Control jobs looked at to tell which runs the app started (a job is listed through its run).
MAX_JOBS = 200
MAX_DAYS = 90
_HEAD_BYTES = 2048
_TAIL_BYTES = 4096
OUTCOME_MAX = 90

GROUP_ORDER = ("batched", "consolidate", "summaries", "triage", "checks_map", "other")
GROUP_TITLES = {"batched": "Batched runs", "consolidate": "Consolidate", "summaries": "Summaries and equations",
                "triage": "Triage", "checks_map": "Checks and map", "other": "Other"}

# What the run list leaves out, in one place. A run's command is the part of its log name after the run id
# (`summaries`, `discovery-backlog-triage`; an ingest run's log has none, read as `ingest`).
#  - dry runs: they change nothing;
#  - read-only commands: they report and change nothing;
#  - lab experiments: they belong to the experiment reports, not to the library's history;
#  - the scheduled runs: shown on top from their own records.
LEFT_OUT_READ_ONLY = {"zotero-inventory", "doctor", "status", "control", "merges-review", "experiment-report",
                      "discovery-status", "discovery-alerts-status", "discovery-backlog-status",
                      "discovery-backfill-status", "logs-status", "discovery-alerts-match-sample",
                      "discovery-alerts-mailboxes"}
LEFT_OUT_PREFIXES = ("experiment-", "ask-eval", "ask-bench", "pqa-")
SCHEDULED = {"discovery-run", "discovery-collect"}


def left_out(command: str) -> bool:
    """Whether a command's runs stay off the run list (see the list above)."""
    return (command == "dry-run" or command.endswith("-dry-run") or command in LEFT_OUT_READ_ONLY
            or command.startswith(LEFT_OUT_PREFIXES) or command in SCHEDULED)


# Plain names; a command not named here reads as its words (`discovery-add-ticked` -> "Discovery add ticked").
NAMES = {"ingest": "Ingest", "consolidate": "Consolidate", "merges-accept": "Merges accepted",
         "merges-reject": "Merges rejected", "merges-revert": "Consolidate run reverted", "summaries": "Summaries",
         "equations": "Equations fill", "check": "Check", "map-build": "Concept map build",
         "map-place": "Concept map place", "map-name": "Concept map naming", "map-regroup": "Concept map regroup",
         "all": "Render notes and hubs", "hubs": "Render hubs", "render": "Render notes", "db-build": "Database build",
         "discovery-triage": "Triage", "discovery-backlog-triage": "Backlog triage",
         "discovery-backfill-triage": "Backfill triage", "discovery-triage-trial": "Triage trial",
         "refs-resolve": "References resolved"}


def _kind(command: str) -> str:
    if command == "consolidate" or command.startswith("merges-"):
        return "consolidate"
    if command in ("summaries", "equations", "equations-fill"):
        return "summaries"
    if command.startswith("discovery-") and command.endswith(("triage", "triage-trial")):
        return "triage"
    if command == "check" or command.startswith("map-"):
        return "checks_map"
    return "other"


def _name(command: str) -> str:
    return NAMES.get(command) or command.replace("-", " ").capitalize()


# ---------- reading ----------

_LOG = re.compile(r"^(\d{8}T\d{6}Z)(?:-(.+))?\.log$")
_LINE_TIME = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)")
# Log lines a short outcome never comes from: they say where things are or what usage is.
_NOT_OUTCOME = ("Usage now:", "Log:", "Report:", "Key citations")
# A machine-readable result line (`trial-triage-result: {...}`), written for the scripts, not for reading.
_MACHINE = re.compile(r"^[\w-]+-result: [{\[]")
_RECORD_TYPES = ("summaries", "equations", "consolidate", "check", "run", "map-name", "map-place")


def _utc(stamp: str) -> float:
    return datetime.strptime(stamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).timestamp()


def _local_time(text: str) -> Optional[float]:
    """A script log line's local `YYYY-MM-DD HH:MM:SS` as a timestamp."""
    match = _LINE_TIME.match(text)
    if not match:
        return None
    try:
        return time.mktime(time.strptime(match.group(1), "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def _iso(ts: Optional[float]) -> Optional[str]:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="minutes") if ts else None


def _ends(path: Path) -> Tuple[List[str], List[str]]:
    """The first and last lines of a log, from its first and last few kilobytes only."""
    try:
        with path.open("rb") as fh:
            head = fh.read(_HEAD_BYTES).decode("utf-8", "replace").splitlines()
            fh.seek(0, 2)
            size = fh.tell()
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read().decode("utf-8", "replace").splitlines()
            if size > _TAIL_BYTES and tail:
                tail = tail[1:]      # the first line read from the middle of the file is cut
    except OSError:
        return [], []
    return head[:3], tail


def _message(line: str) -> str:
    """A run log line's message, without its time, level and logger."""
    match = re.match(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:,\d+)? \w+ [\w.]+: (.*)$", line)
    return (match.group(1) if match else line).strip()


def _short(text: str) -> str:
    text = text.strip()
    return text if len(text) <= OUTCOME_MAX else text[:OUTCOME_MAX - 3].rstrip() + "..."


def _records(data_dir: Path, since: float) -> Dict[Tuple[str, str], Dict[str, Any]]:
    """The run records of the kinds the list words outcomes from, by (type, run id stamp). Paper records, most of
    the file, are told by their first characters and never parsed."""
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    heads = tuple(f'{{"type": "{t}"' for t in _RECORD_TYPES)
    try:
        fh = (data_dir / "run_log.jsonl").open(encoding="utf-8")
    except OSError:
        return out
    with fh:
        for line in fh:
            if not line.startswith(heads):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            run_id = str(rec.get("run_id") or "")
            stamp = run_id[:16] if run_id else _record_stamp(rec)
            if not stamp:
                continue
            try:
                if _utc(stamp) < since:
                    continue
            except ValueError:
                continue
            out[(str(rec.get("type")), stamp)] = rec
    return out


def _record_stamp(rec: Mapping[str, Any]) -> str:
    """A record with no run id (a map place) by its start time, as a run id stamp."""
    try:
        return datetime.fromisoformat(str(rec.get("started")).replace("Z", "+00:00")).strftime("%Y%m%dT%H%M%SZ")
    except ValueError:
        return ""


_RECORD_OF = {"ingest": "run", "summaries": "summaries", "equations": "equations", "consolidate": "consolidate",
              "check": "check", "map-name": "map-name", "map-place": "map-place"}


def _record_for(recs: Mapping[Tuple[str, str], Any], kind: str, stamp: str) -> Optional[Mapping[str, Any]]:
    """The run's record: the one with its run id, else (a record keyed by its start time, a map place) the one of
    its kind that started within two minutes of the log."""
    exact = recs.get((kind, stamp))
    if exact is not None:
        return exact
    at = _utc(stamp)
    near = [(abs(_utc(s) - at), r) for (k, s), r in recs.items() if k == kind and abs(_utc(s) - at) <= 120]
    return min(near, key=lambda x: x[0])[1] if near else None


def _record_outcome(command: str, rec: Mapping[str, Any]) -> Optional[str]:
    """A short outcome from a run record's own counts."""
    def n(key: str) -> int:
        value = rec.get(key)
        return len(value) if isinstance(value, (list, dict)) else int(value or 0)
    if command == "consolidate":
        text = f"{n('applied')} applied, {n('pending')} to review"
        return text + ("; refused partway" if rec.get("outcome") == "refused" else "")
    if command == "summaries":
        return _count(n("concepts_ok"), "concept") + (f", {n('refused')} refused" if n("refused") else "")
    if command == "equations":
        return _count(n("equations_ok"), "equation") + (f", {n('refused')} refused" if n("refused") else "")
    if command == "check":
        return f"{_count(n('checked'), 'paper')} checked, {_count(n('flagged_rows'), 'row')} flagged"
    if command == "map-name" and rec.get("groups") is not None:
        return f"{_count(n('groups'), 'group')} named"
    if command == "map-place":
        return f"{n('placed')} placed, {n('unplaced')} unplaced"
    return None


def _count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _log_outcome(tail: Sequence[str]) -> str:
    """The run's `done:` line (up to its usage part), else its last line that says what happened."""
    messages = [_message(line) for line in tail if _LINE_TIME.match(line)]
    for text in reversed(messages):
        if text.startswith("done: "):
            return _short(re.split(r"; (?:5-hour|weekly) ", text[len("done: "):], maxsplit=1)[0])
    for text in reversed(messages):
        if text and not text.startswith(_NOT_OUTCOME) and not _MACHINE.match(text):
            return _short(text)
    return ""


def _is_dry(head: Sequence[str], tail: Sequence[str]) -> bool:
    """A run that says it is a dry run, in its first line or its result line (`logs slim (dry run)`, `discovery
    tidy (dry run, nothing written ...)`, `... waiting (dry run: would add them)`), whatever its log is named."""
    return any("(dry run" in line for line in [*head[:2], *tail[-4:]])


def _holders(cfg: Config) -> List[str]:
    """The commands the library and discovery locks are held for now (`summaries --limit 40`, `ingest run <id>`)."""
    out = []
    for domain in (LIBRARY, DISCOVERY):
        holder = held_by(lock_path(cfg.data_dir, domain)) or ""
        out.append(holder.split(" ", 2)[2] if holder.startswith("pid ") and holder.count(" ") >= 2 else holder)
    return [h for h in out if h]


# ---------- runners: the weekly run, the discovery run, batched runs, control jobs ----------

class _Window:
    def __init__(self, start: float, end: float, label: str, by: str) -> None:
        self.start, self.end, self.label, self.by = start, end, label, by

    def holds(self, at: float) -> bool:
        return self.start - 1 <= at <= self.end + 1


def _blocks(lines: Sequence[str], marker: str) -> List[List[str]]:
    starts = [i for i, line in enumerate(lines) if marker in line]
    return [list(lines[a:b]) for a, b in zip(starts, starts[1:] + [len(lines)])]


def _read_lines(path: Path) -> List[str]:
    try:
        return path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []


def _weekly_windows(cfg: Config, since: float, running: bool, now: float) -> List[_Window]:
    from ..waiting import WEEKLY_START
    blocks = [b for b in _blocks(_read_lines(cfg.data_dir / "weekly_run.log"), WEEKLY_START)]
    out = []
    for i, block in enumerate(blocks):
        start = _local_time(block[0])
        if start is None or start < since:
            continue
        times = [t for t in (_local_time(line) for line in block) if t is not None]
        last = i == len(blocks) - 1
        out.append(_Window(start, now if last and running else max(times), "Scheduled ingest", "scheduled_ingest"))
    return out


def _batch_command(block: Sequence[str]) -> str:
    """The command a batched run ran, from its start line: `summaries (5-hour max ...)` -> `summaries`."""
    text = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d ", "", block[0]) if block else ""
    command = text.partition("start: ")[2]
    return re.sub(r" \([^()]*(?:\([^()]*\)[^()]*)*\)\s*$", "", command).strip()


def _short_command(command: str) -> str:
    """The words of a command before its first option, with an ingest rerun's kind kept:
    `discovery backlog triage -r subscription` -> `discovery backlog triage`."""
    words = command.split()
    head: List[str] = []
    for word in words:
        if word.startswith("-"):
            if head[-1:] == ["rerun"]:
                head.append(word)
            break
        head.append(word)
    return " ".join(head) or command


def _batched(cfg: Config, since: float, now: float) -> List[Dict[str, Any]]:
    from ..auto_log import blocks as auto_blocks
    from .status import auto_live
    runs = [b for b in auto_blocks(_read_lines(cfg.data_dir / "auto_run.log")) if b.started]
    # Of the runs whose lines name no process only the newest can still be going: they run one after another.
    newest = next((b for b in reversed(runs) if b.pid is None), None)
    out = []
    for run in runs:
        block = run.lines
        start = _local_time(block[0])
        if start is None or start < since:
            continue
        result, why = results.auto_result(block, (run.pid is not None or run is newest) and auto_live(cfg, run))
        times = [t for t in (_local_time(line) for line in block) if t is not None]
        end = now if result == "running" else max(times)
        command = _batch_command(block)
        short = _short_command(command)
        last = re.sub(r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d (?:end: |done: |stop: )?", "", block[-1])
        out.append({"id": f"batched-{datetime.fromtimestamp(start):%Y%m%dT%H%M%S}", "kind": "batched",
                    "command": command, "name": f"Batched run · {short}", "at": start, "end": end,
                    "outcome": _short(last), "result": result, "result_why": why,
                    "log": str(cfg.data_dir / "auto_run.log"), "slug": short.split(" --", 1)[0].replace(" ", "-")})
    return out


def _job_command(job: Mapping[str, Any]) -> str:
    """What a control job ran: `batched`, `weekly`, `discovery` for the scripts, else zotwise's command words
    joined as in a log name (`db-build`)."""
    action = str(job.get("action") or "")
    argv = [str(a) for a in job.get("argv") or []]
    if action.startswith("auto_run") or any(a.endswith(("auto_run.sh", "auto_backlog.sh")) for a in argv):
        return "batched"
    if action.startswith("weekly_run") or any(a.endswith("weekly_run.sh") for a in argv):
        return "weekly"
    if action.startswith("discovery_run") or any(a.endswith("discovery_run.sh") for a in argv):
        return "discovery"
    words: List[str] = []
    if "zotwise" in argv:
        for word in argv[argv.index("zotwise") + 1:]:
            if word.startswith("-"):
                break
            words.append(word)
    return "-".join(words) or action.replace(".", "-")


def _job_dry(job: Mapping[str, Any]) -> bool:
    return any(str(a) in ("--dry-run", "-n", "--check", "--plan") for a in job.get("argv") or [])


def _job_time(job: Mapping[str, Any], key: str) -> Optional[float]:
    try:
        return datetime.fromisoformat(str(job.get(key))).timestamp() if job.get(key) else None
    except ValueError:
        return None


# ---------- the list ----------

def runs_history(cfg: Config, runs: Optional[Mapping[str, Any]] = None, sched: Optional[Mapping[str, Any]] = None,
                 merges: Optional[Mapping[str, Any]] = None) -> Dict[str, Any]:
    """{"top": the scheduled runs, "groups": every other run by kind, "bounds": the caps}. `runs`, `sched` and
    `merges` are the snapshot's own last_runs, schedules and merges sections when it has them, so the stores are
    read once."""
    from .status import last_runs, merges as merges_section, schedules
    now = time.time()
    since = now - MAX_DAYS * 86400
    runs = last_runs(cfg) if runs is None else runs
    sched = schedules(cfg) if sched is None else sched
    folder = cfg.data_dir / RUNS_DIR
    try:
        names = [p.name for p in folder.iterdir()]
    except OSError:
        names = []
    found = []
    for name in names:
        match = _LOG.match(name)
        if not match:
            continue
        command = match.group(2) or "ingest"
        try:
            at = _utc(match.group(1))
        except ValueError:
            continue
        found.append((at, command, name))
    found.sort(reverse=True)
    nightly_log = next((folder / n for _, c, n in found if c == "discovery-collect"), None)
    kept = [f for f in found if f[0] >= since and not left_out(f[1])]
    windows = _weekly_windows(cfg, since, ((runs.get("weekly") or {}).get("result") == "running"), now)
    for at, command, name in found:
        if command == "discovery-run" and at >= since:
            end = _mtime(folder / name) or at
            windows.append(_Window(at, end, "Scheduled discovery", "scheduled_discovery"))
    batched = _batched(cfg, since, now)
    # The cap is per group. Each group's logs are read newest first until it holds MAX_RUNS runs, so a dry run
    # told only by its own words does not take a place, and no log past the cap is opened.
    by_group: Dict[str, List[Tuple[float, str, str]]] = {}
    for at, command, name in kept:
        by_group.setdefault(_kind(command), []).append((at, command, name))
    recs = _records(cfg.data_dir, since)
    holders = _holders(cfg)
    newest: Dict[str, float] = {}
    for at, command, _name in kept:
        newest.setdefault(command, at)
    rows: List[Dict[str, Any]] = []
    capped = 0
    for items in by_group.values():
        taken = 0
        for i, (at, command, name) in enumerate(items):
            if taken >= MAX_RUNS:
                capped += len(items) - i
                break
            row = _log_row(cfg, folder / name, at, command, recs, holders, newest.get(command) == at)
            if row is not None:
                rows.append(row)
                taken += 1
    batched.sort(key=lambda b: b["at"], reverse=True)
    capped += max(0, len(batched) - MAX_RUNS)
    rows += [dict(b) for b in batched[:MAX_RUNS]]
    _starters(cfg, rows, windows, batched, since, now, found)
    _consolidate_revert(cfg, rows, recs, merges if merges is not None else _merges_or_none(cfg, merges_section))
    top = _top(runs, sched, nightly_log)
    last = _last(cfg, now, found, rows, windows, batched, top, recs, holders)
    groups = []
    for kind in GROUP_ORDER:
        members = sorted((r for r in rows if r["kind"] == kind), key=lambda r: r["at"], reverse=True)
        # A job with no run log of its own can take a group past the cap.
        capped += max(0, len(members) - MAX_RUNS)
        members = members[:MAX_RUNS]
        for r in members:
            r["started"] = _iso(r.pop("at"))
            r["ended"] = _iso(r.pop("end", None))
            r.pop("slug", None)
        groups.append({"kind": kind, "title": GROUP_TITLES[kind], "count": len(members), "rows": members})
    return {"top": top, "groups": groups, "last": last,
            "bounds": {"max_runs": MAX_RUNS, "max_days": MAX_DAYS, "left_out_by_cap": capped}}


def _mtime(path: Path) -> Optional[float]:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def _merges_or_none(cfg: Config, section: Any) -> Optional[Mapping[str, Any]]:
    try:
        return section(cfg)
    except Exception:   # noqa: BLE001  (a merges file that does not parse leaves Revert off, not the list empty)
        return None


def _log_row(cfg: Config, path: Path, at: float, command: str, recs: Mapping[Tuple[str, str], Any],
             holders: Sequence[str], newest: bool) -> Optional[Dict[str, Any]]:
    head, tail = _ends(path)
    if _is_dry(head, tail):
        return None
    stamp = path.name[:16]
    rec = _record_for(recs, _RECORD_OF[command], stamp) if command in _RECORD_OF else None
    # Running: the newest run of its command, not ended in its log, while a lock is held for that same command.
    live = newest and results.exit_line(tail) is None and not any(
        ("interrupted (" in t or "run ended by" in t) for t in tail[-3:]) and any(
        _same_command(_holder_command(h), command) for h in holders)
    result, why = results.log_result(tail, rec, live)
    outcome = (_record_outcome(command, rec) if rec else None) or _log_outcome(tail)
    row: Dict[str, Any] = {"id": path.stem, "kind": _kind(command), "command": command, "name": _name(command),
                           "at": at, "end": _mtime(path), "outcome": outcome, "result": result, "result_why": why,
                           "log": str(path), "started_by": "typed", "started_in": None, "job": None, "slug": command}
    if command == "consolidate":
        row["run_id"] = stamp
    return row


def _starters(cfg: Config, rows: List[Dict[str, Any]], windows: Sequence[_Window], batched: Sequence[Dict[str, Any]],
              since: float, now: float, found: Sequence[Tuple[float, str, str]]) -> None:
    """Who started each run: a control job (the app), else the nearest runner whose time holds it (a batched run
    of the same command, else the weekly or discovery run), else a typed command. A job with no run of its own
    (a short command that keeps no run log) is listed by itself."""
    batch_windows = [(_Window(b["at"], b["end"], b["name"], "batched"), b["slug"]) for b in batched]
    for row in rows:
        row.setdefault("started_by", "typed")
        row.setdefault("started_in", None)
        row.setdefault("job", None)
        nearest = _runner_of(row, windows, batch_windows)
        if nearest is not None:
            row["started_by"], row["started_in"] = nearest.by, nearest.label
    for job in (j.describe() for j in records.list_jobs(cfg.data_dir, MAX_JOBS)):
        start = _job_time(job, "started")
        if start is None or start < since or _job_dry(job) or _job_read_only(job):
            continue
        command = _job_command(job)
        if command in ("weekly", "discovery"):
            continue        # shown on top, from the scheduled run's own record
        end = _job_time(job, "ended") or now
        mine = sorted((r for r in rows if r["job"] is None and start - 5 <= r["at"] <= end + 1
                       and (r["kind"] == "batched" if command == "batched" else _same_command(command, r["command"]))),
                      key=lambda r: r["at"])
        if mine:
            mine[0].update(started_by="app", started_in=None, job=job["id"])
            continue
        # A job whose run log is on file but not listed (past the cap, or a dry run by its own words) is not listed
        # by itself either.
        if left_out(command) or any(start - 5 <= at <= end + 1 and _same_command(command, c) for at, c, _n in found):
            continue
        rows.append({"id": job["id"], "kind": "batched" if command == "batched" else _kind(command),
                     "command": command, "name": str(job.get("action") or command) if command == "batched"
                     else _name(command), "at": start, "end": _job_time(job, "ended"), "outcome": "",
                     "result": job["result"], "result_why": job["result_why"], "log": job.get("log"),
                     "started_by": "app", "started_in": None, "job": job["id"]})


def _runner_of(row: Mapping[str, Any], windows: Sequence[_Window],
               batch_windows: Sequence[Tuple[_Window, str]]) -> Optional[_Window]:
    """The runner whose time holds a run: a batched run of the same command first, else the weekly or discovery
    run; the latest to start when several do."""
    if row["kind"] == "batched":
        inside = [w for w in windows if w.holds(row["at"])]
    else:
        inside = [w for w, slug in batch_windows if w.holds(row["at"]) and _same_command(slug, row["command"])]
        inside = inside or [w for w in windows if w.holds(row["at"])]
    return max(inside, key=lambda w: w.start) if inside else None


# ---------- the last run: the newest lock take ----------

# How many takes back the last run is looked for, past dry runs and runs whose log says they were dry.
_LAST_TRIES = 20
# A run log is opened before its command takes its lock; a run that waited long for usage first took it late.
_LOG_BEFORE_TAKE_S = 12 * 3600
_RUN_ID = re.compile(r"^\d{8}T\d{6}Z(?:-[\w-]+)?$")


def _lock_events(data_dir: Path, now: float) -> List[Dict[str, Any]]:
    """This month's lock history, or last month's too when this month has no take yet (the month files are UTC)."""
    def read(month: str) -> List[Dict[str, Any]]:
        out = []
        for line in _read_lines(data_dir / HISTORY_DIR / f"{month}.jsonl"):
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict) and isinstance(event.get("t"), (int, float)):
                out.append(event)
        return out
    month = time.strftime("%Y-%m", time.gmtime(now))
    events = read(month)
    if not any(e.get("event") == "take" for e in events):
        year, mon = int(month[:4]), int(month[5:])
        events = read(f"{year - 1}-12" if mon == 1 else f"{year}-{mon - 1:02d}") + events
    return events


# Lock takes the Last line passes over, so the run before shows. A dry run changes nothing, though some take a lock
# (`discovery run --dry-run` does). The app's background Zotero snapshot check runs before every refresh, so it would
# hide every real run; it records its own holder words so that a `zotero inventory` typed in the terminal still shows.
_SKIPPED_FLAGS = frozenset({"--dry-run", "-n", "--plan"})
_SKIPPED_HOLDERS = frozenset({"zotero inventory --if-changed"})


def _skipped_holder(holder: str) -> bool:
    return " ".join(holder.split()) in _SKIPPED_HOLDERS or not _SKIPPED_FLAGS.isdisjoint(holder.split())


def _last(cfg: Config, now: float, found: Sequence[Tuple[float, str, str]], rows: Sequence[Dict[str, Any]],
          windows: Sequence[_Window], batched: Sequence[Dict[str, Any]], top: Sequence[Dict[str, Any]],
          recs: Mapping[Tuple[str, str], Any], holders: Sequence[str]) -> Optional[Dict[str, Any]]:
    """The most recent zotwise command that took the library or the discovery lock, wherever it was started: its
    History name (the scheduled or batched run that started it, when one did), the holder's words, when it took
    and let go of the lock, and the result and outcome its run log gives, as History reads them. Every command
    that takes a lock counts, experiments too; a dry run does not. None with no take on file."""
    events = _lock_events(cfg.data_dir, now)
    takes = sorted((e for e in events if e.get("event") == "take"), key=lambda e: e["t"], reverse=True)
    for take in takes[:_LAST_TRIES]:
        holder = str(take.get("holder") or "").strip()
        if not holder or _skipped_holder(holder):
            continue
        t = float(take["t"])
        released = [e["t"] for e in events if e.get("event") == "release" and e.get("pid") == take.get("pid")
                    and e.get("lock") == take.get("lock") and e["t"] >= t]
        ended = min(released) if released else None
        got = _last_row(cfg, holder, t, found, rows, recs, holders, ended is None)
        if got is False:
            continue        # its own log says it was a dry run
        base = {"command": holder, "started": _iso(t), "ended": _iso(ended)}
        if got is None:
            words = " ".join(w for w in holder.split() if not _RUN_ID.match(w))
            return {"name": words, **base, "result": None, "result_why": None, "outcome": None, "log": None}
        row = got
        name, result, why = row["name"], row["result"], row["result_why"]
        batch_windows = [(_Window(b["at"], b["end"], b["name"], "batched"), b["slug"]) for b in batched]
        runner = _runner_of(row, windows, batch_windows) if "at" in row else None
        label = row.get("started_in") or (runner.label if runner else None)
        night = next((r for r in top if r["kind"] == "nightly_collect"), None)
        if (night and night.get("last") and row.get("log") and night["last"].get("log") == row.get("log")):
            label = night["name"]   # the night's own collect, which History shows on top
        if label:
            name = label
            own = _runner_result(label, row.get("at"), batched, top)
            if own is not None:
                result, why = own
        return {"name": name, **base, "result": result, "result_why": why, "outcome": row.get("outcome") or None,
                "log": row.get("log")}
    return None


def _last_row(cfg: Config, holder: str, t: float, found: Sequence[Tuple[float, str, str]],
              rows: Sequence[Dict[str, Any]], recs: Mapping[Tuple[str, str], Any], holders: Sequence[str],
              holding: bool) -> Any:
    """The run log row of a lock take: History's own row when it lists the run, else one read the same way. None
    when no run log matches, False when the matched log says it was a dry run. A holder that names its run id is
    matched by it; else the newest log of the same command opened up to 12 hours before the take."""
    path = None
    folder = cfg.data_dir / RUNS_DIR
    ids = [w for w in holder.split() if _RUN_ID.match(w)]
    command = _holder_command(holder)
    for run_id in ids:
        hit = next(((at, c, n) for at, c, n in found if n == f"{run_id}.log" or n.startswith(f"{run_id}-")
                    or n[:-4] == run_id), None)
        if hit:
            at, command, name = hit
            path = folder / name
            break
    if path is None:
        near = [(at, c, n) for at, c, n in found
                if t - _LOG_BEFORE_TAKE_S <= at <= t + 5 and _same_command(command, c)]
        if not near:
            return None
        at, command, name = max(near)
        path = folder / name
    mine = next((r for r in rows if r.get("id") == path.stem and "at" in r), None)
    if mine is not None:
        return mine
    row = _log_row(cfg, path, at, command, recs, holders if holding else [], True)
    return False if row is None else row


def _runner_result(label: str, at: Optional[float], batched: Sequence[Dict[str, Any]],
                   top: Sequence[Dict[str, Any]]) -> Optional[Tuple[Any, Any]]:
    """A runner's own result: a batched run's from its block, a scheduled run's from its last run."""
    for b in batched:
        if b["name"] == label and at is not None and b["at"] - 1 <= at <= b["end"] + 1:
            return b["result"], b["result_why"]
    for row in top:
        if row["name"] == label and row.get("last"):
            return row["last"].get("result"), row["last"].get("result_why")
    return None


# Command words whose run log is named otherwise: `equations fill` logs as `equations`, `ingest run` as an ingest.
_LOG_NAME = {"equations-fill": "equations", "ingest-run": "ingest"}


def _same_command(a: str, b: str) -> bool:
    """A batched run's, a job's or a lock holder's command against a run log's: `ingest` runs log as `ingest`, a
    rerun too."""
    a, b = (_LOG_NAME.get(x.replace(" ", "-"), x.replace(" ", "-")) for x in (a, b))
    return a == b or (a.startswith("ingest") and b == "ingest")


def _holder_command(holder: str) -> str:
    """A lock holder's command words: `discovery collect`, `ingest run 20261208T183005Z` -> `ingest-run`,
    `all (render)` -> `all`."""
    words = []
    for word in holder.split():
        if word.startswith(("-", "(")) or re.match(r"^\d{8}T", word):
            break
        words.append(word)
    return "-".join(words)


def _job_read_only(job: Mapping[str, Any]) -> bool:
    """A job of a read action (a status, a report, a dry run) changes nothing and is not listed."""
    from .actions import ActionError, find
    try:
        return find(str(job.get("action") or "")).kind == "read"
    except ActionError:
        return False


def _consolidate_revert(cfg: Config, rows: Sequence[Dict[str, Any]], recs: Mapping[Tuple[str, str], Any],
                        merges: Optional[Mapping[str, Any]]) -> None:
    """Whether Revert applies to each consolidate run: its merges still in the merges file. A run whose record
    applied some and none are left has been reverted."""
    still = {str(r.get("run_id")): int(r.get("applied") or 0) for r in (merges or {}).get("runs") or []}
    for row in rows:
        if row["command"] != "consolidate":
            continue
        if not row.get("run_id"):
            continue        # a job that ended before its run wrote a log: nothing of it to revert
        rec = recs.get(("consolidate", row["run_id"])) or {}
        applied = int(rec.get("applied") or 0) or still.get(row["run_id"], 0)
        left = still.get(row["run_id"], 0)
        row["revert"] = {"applies": merges is not None and left > 0, "still_applied": left, "applied": applied,
                         "reverted": merges is not None and applied > 0 and left == 0}


def _top(runs: Mapping[str, Any], sched: Mapping[str, Any], nightly_log: Optional[Path]) -> List[Dict[str, Any]]:
    weekly, sunday = runs.get("weekly"), runs.get("sunday")
    night = (sched.get("collect") or {}).get("last")

    def schedule(name: str) -> Dict[str, Any]:
        s = sched.get(name) or {}
        return {"installed": bool(s.get("installed")), "next": s.get("next"), "fix": s.get("fix")}
    return [
        {"kind": "scheduled_ingest", "name": "Scheduled ingest", **schedule("weekly"),
         "last": None if not weekly else {
             "started": _local_iso(weekly.get("started")), "ended": _local_iso(weekly.get("ended")),
             "outcome": weekly.get("outcome"), "result": weekly.get("result"), "result_why": weekly.get("result_why"),
             "log": weekly.get("log"), "note": weekly.get("note")}},
        {"kind": "scheduled_discovery", "name": "Scheduled discovery", **schedule("sunday"),
         "last": None if not sunday else {
             "started": sunday.get("started_local"), "ended": None,
             "outcome": (sunday.get("parts") or {}).get("text") or sunday.get("outcome"),
             "result": sunday.get("result"), "result_why": sunday.get("result_why"), "log": sunday.get("log"),
             "note": sunday.get("note")}},
        {"kind": "nightly_collect", "name": "Nightly discovery collect", **schedule("collect"),
         "last": None if not night else {
             # The night's state file gives when it ended; its own log's name gives when it started.
             "started": _iso(_utc(nightly_log.name[:16])) if nightly_log else None,
             "ended": _utc_iso(night.get("last")), "outcome": night.get("result"),
             "result": night.get("state"), "result_why": night.get("result_why"),
             "log": str(nightly_log) if nightly_log else None, "note": None}},
    ]


def _local_iso(text: Optional[str]) -> Optional[str]:
    """A script log's local `YYYY-MM-DD HH:MM:SS` as a local ISO time, to the minute."""
    ts = _local_time(text) if text else None
    return _iso(ts) if ts else text


def _utc_iso(text: Optional[str]) -> Optional[str]:
    try:
        return datetime.fromisoformat(str(text)).astimezone().isoformat(timespec="minutes") if text else None
    except ValueError:
        return text
