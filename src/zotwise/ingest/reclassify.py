"""`zotwise ingest reclassify-limits`: the one-time correction that uncounts failures caused by a usage limit.

Before the `rejected` status was recognized, a session stopped by a usage limit could be counted as a failure. For
every failed paper line in the run log whose session transcript has a `rejected` `rate_limit_event`, that failure
is removed from the paper's count in state, that run's `extractions` row is deleted (a run records none for such a
session), and one run log line is appended (outcome `reclassified_usage_limit`). Earlier run log lines are never
changed.

Which transcript belongs to which failure: a retry renames the earlier transcript to <key>.<timestamp>.log,
where the timestamp is the retry's, not the failed run's. So a transcript is matched to a failed line by
time: the session's last event timestamp (or the file's modification time when no event carries one) must
fall between the line's `extracted_at` and its `ts`, with a little slack.

Safe to run twice: the state change and a marker in the `meta` table commit together, and the run log line
is written after. A second run skips a failure that has a log line, and writes only the missing log line
for one whose marker is in state but whose line is not (a kill between the two).
"""

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, TextIO, Tuple

from ..console import alert, say
from ..config import Config
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from . import state as st
from .extract import FAILED, utc_iso
from .report import append_log
from .transcript import read_transcript, rejected_line

logger = logging.getLogger(__name__)
OUTCOME = "reclassified_usage_limit"
SLACK = timedelta(seconds=120)      # the run log's `ts` is written a moment after the session ends


@dataclass(frozen=True)
class Found:
    """One failure to reclassify."""

    item_key: str
    skill_version: str
    run_id: str              # the run in which the paper failed
    transcript: Path
    stop_line: str

    @property
    def marker(self) -> str:
        return f"reclassified:{self.item_key}:{self.skill_version}:{self.run_id}"


def _when(text: Optional[str]) -> Optional[datetime]:
    if not text:
        return None
    try:
        stamp = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    # A stamp without a zone cannot be compared with the run log's UTC ones; it is not used.
    return stamp if stamp.tzinfo is not None else None


def _ended(path: Path, text: str) -> datetime:
    """The session's last event timestamp, else the file's modification time."""
    last: Optional[datetime] = None
    for line in text.splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        stamp = _when(event.get("timestamp")) if isinstance(event, dict) else None
        if stamp is not None and (last is None or stamp > last):
            last = stamp
    return last or datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)


def _log_lines(path: Path) -> List[Dict[str, Any]]:
    if not path.exists():
        return []
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            event = json.loads(raw)
        except ValueError:
            continue    # a line cut by a kill; nothing to read from it
        if isinstance(event, dict):
            lines.append(event)
    return lines


def _rejected_transcripts(logs: Path, key: str) -> Iterable[Tuple[Path, datetime, str]]:
    """(transcript, session end, stop line) for each of the paper's transcripts with a `rejected` event."""
    for path in sorted(logs.glob(f"{key}.log")) + sorted(logs.glob(f"{key}.*.log")):
        text = path.read_text(encoding="utf-8", errors="replace")
        t = read_transcript(text)
        if t.rejected is not None:
            yield path, _ended(path, text), t.limit or rejected_line(t.rejected)


def find(cfg: Config) -> List[Found]:
    """Every failed paper line whose session's transcript has a `rejected` event, in run log order."""
    found: List[Found] = []
    used: set = set()
    for line in _log_lines(cfg.data_dir / "run_log.jsonl"):
        if line.get("type") != "paper" or line.get("outcome") != "failed":
            continue
        key, version = line.get("item_key"), line.get("skill_version")
        start, end = _when(line.get("extracted_at")), _when(line.get("ts"))
        if not key or not version or start is None or end is None:
            continue
        for path, ended, stop in _rejected_transcripts(cfg.data_dir / "logs" / version, key):
            if path not in used and start - SLACK <= ended <= end + SLACK:
                used.add(path)
                found.append(Found(key, version, line.get("run_id") or "", path, stop))
                break
    return found


def _logged(cfg: Config) -> set:
    return {(line.get("item_key"), line.get("skill_version"), line.get("reclassified_run_id"))
            for line in _log_lines(cfg.data_dir / "run_log.jsonl") if line.get("outcome") == OUTCOME}


def _apply(conn, f: Found) -> Optional[int]:
    """Remove the failure from the count, with the marker, in one transaction. Returns the new count, or
    None when the marker was already there (state done by an earlier, interrupted run)."""
    if st.get_meta(conn, f.marker) is not None:
        return None
    row = conn.execute("SELECT count, held FROM failures WHERE item_key = ? AND skill_version = ?",
                       (f.item_key, f.skill_version)).fetchone()
    count = max((row["count"] if row else 0) - 1, 0)
    if row is not None:
        # A hold that rested on this failure goes with it; a hold with enough other failures stays.
        held = int(bool(row["held"]) and count >= st.HOLD_AFTER)
        conn.execute("UPDATE failures SET count = ?, held = ? WHERE item_key = ? AND skill_version = ?",
                     (count, held, f.item_key, f.skill_version))
    # The failed run's own extractions row goes with the count, in the same transaction, so state never holds one
    # without the other. Deleted, not relabelled: a run records no row for such a session, so this leaves state as
    # a run would have.
    conn.execute("DELETE FROM extractions WHERE item_key = ? AND skill_version = ? AND run_id = ? AND outcome = ?",
                 (f.item_key, f.skill_version, f.run_id, FAILED))
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f.marker, utc_iso()))
    conn.commit()
    return count


def reclassify(cfg: Config, out: TextIO, dry_run: bool = False) -> int:
    """List, and unless `dry_run` apply, the reclassifications. Takes the library lock to write."""
    found = find(cfg)
    logged = _logged(cfg)
    todo = [f for f in found if (f.item_key, f.skill_version, f.run_id) not in logged]
    for f in found:
        done = f not in todo
        say(f"{f.item_key}  {f.skill_version}  failed in run {f.run_id}  {f.transcript.name}"
            f"{'  (already reclassified)' if done else ''}\n    {f.stop_line}", out)
    if dry_run or not todo:
        say(f"{len(todo)} to reclassify{' (dry run, nothing changed)' if dry_run else ''}", out)
        return 0
    db = cfg.data_dir / "state.sqlite"
    if not db.exists():
        alert("No state database: nothing to reclassify.", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), "ingest reclassify-limits", lambda m: say(m, out)):
            conn = st.connect(db)
            try:
                for f in todo:
                    count = _apply(conn, f)
                    if count is None:
                        row = conn.execute("SELECT count FROM failures WHERE item_key = ? AND skill_version = ?",
                                           (f.item_key, f.skill_version)).fetchone()
                        count = row["count"] if row else 0
                    append_log(cfg.data_dir / "run_log.jsonl", {
                        "type": "paper", "ts": utc_iso(), "run_id": f.run_id, "skill_version": f.skill_version,
                        "item_key": f.item_key, "outcome": OUTCOME, "reclassified_run_id": f.run_id,
                        "reason": f.stop_line, "transcript": f.transcript.name, "failure_count": count})
            finally:
                conn.close()
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    say(f"Reclassified {len(todo)}: {', '.join(f.item_key for f in todo)}", out)
    return 0
