"""`zotwise ingest reclassify-auth`: the one-time correction that uncounts failures caused by a lost login.

Before an authentication error was recognized, a session that never reached the model because `claude` was not
logged in was counted as a failed paper (run 20261111T021503Z: three of them, and the run stopped on three
consecutive failures). For every failed paper line in the run log whose session transcript shows the authentication
error (`transcript.Transcript.auth`), that failure is removed from the paper's count in state, that run's
`extractions` row is deleted (a run records none for such a session), and one run log line is appended (outcome
`reclassified_auth`). Earlier run log lines are never changed.

Transcripts are matched to failed lines by time as in `reclassify.py` (the usage-limit correction), and the state
change follows the same rule: the count drops by one, a hold that rested on this failure goes with it. Safe to run
twice the same way: the state change and a marker in `meta` commit together, the run log line comes after, and a
second run skips what is logged and writes only a missing line. A dry run reads only, and takes no lock.
"""

import logging
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Iterable, List, Optional, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from . import state as st
from .extract import FAILED, utc_iso
from .reclassify import SLACK, _ended, _log_lines, _when
from .report import append_log
from .transcript import read_transcript

logger = logging.getLogger(__name__)
OUTCOME = "reclassified_auth"


@dataclass(frozen=True)
class Found:
    """One failure that was an authentication error."""

    item_key: str
    skill_version: str
    run_id: str              # the run in which the paper failed
    transcript: Path
    auth: str                # the error as the transcript shows it

    @property
    def marker(self) -> str:
        return f"reclassified_auth:{self.item_key}:{self.skill_version}:{self.run_id}"


def _auth_transcripts(logs: Path, key: str) -> Iterable[Tuple[Path, datetime, str]]:
    """(transcript, session end, error text) for each of the paper's transcripts with an authentication error."""
    for path in sorted(logs.glob(f"{key}.log")) + sorted(logs.glob(f"{key}.*.log")):
        text = path.read_text(encoding="utf-8", errors="replace")
        auth = read_transcript(text).auth
        if auth is not None:
            yield path, _ended(path, text), auth


def find(cfg: Config) -> List[Found]:
    """Every failed paper line whose session's transcript shows an authentication error, in run log order."""
    found: List[Found] = []
    used: set = set()
    for line in _log_lines(cfg.data_dir / "run_log.jsonl"):
        if line.get("type") != "paper" or line.get("outcome") != "failed":
            continue
        key, version = line.get("item_key"), line.get("skill_version")
        start, end = _when(line.get("extracted_at")), _when(line.get("ts"))
        if not key or not version or start is None or end is None:
            continue
        for path, ended, auth in _auth_transcripts(cfg.data_dir / "logs" / version, key):
            if path not in used and start - SLACK <= ended <= end + SLACK:
                used.add(path)
                found.append(Found(key, version, line.get("run_id") or "", path, auth))
                break
    return found


def _logged(cfg: Config) -> set:
    return {(line.get("item_key"), line.get("skill_version"), line.get("reclassified_run_id"))
            for line in _log_lines(cfg.data_dir / "run_log.jsonl") if line.get("outcome") == OUTCOME}


def _count(conn, f: Found) -> int:
    row = conn.execute("SELECT count FROM failures WHERE item_key = ? AND skill_version = ?",
                       (f.item_key, f.skill_version)).fetchone()
    return row["count"] if row else 0


def _apply(conn, f: Found) -> Optional[int]:
    """Remove the failure from the count, with the marker, in one transaction. Returns the new count, or None
    when the marker was already there (state done by an earlier, interrupted run)."""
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


def reclassify_auth(cfg: Config, out: TextIO, dry_run: bool = False) -> int:
    """List, and unless `dry_run` apply, the reclassifications. Takes the library lock to write."""
    found = find(cfg)
    logged = _logged(cfg)
    todo = [f for f in found if (f.item_key, f.skill_version, f.run_id) not in logged]
    for f in found:
        done = f not in todo
        say(f"{f.item_key}  {f.skill_version}  failed in run {f.run_id}  {f.transcript.name}"
            f"{'  (already reclassified)' if done else ''}\n    {f.auth}", out)
    if dry_run or not todo:
        say(f"{len(todo)} to reclassify{' (dry run, nothing changed)' if dry_run else ''}", out)
        return 0
    db = cfg.data_dir / "state.sqlite"
    if not db.exists():
        alert("No state database: nothing to reclassify.", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), "ingest reclassify-auth", lambda m: say(m, out)):
            conn = st.connect(db)
            try:
                for f in todo:
                    count = _apply(conn, f)
                    append_log(cfg.data_dir / "run_log.jsonl", {
                        "type": "paper", "ts": utc_iso(), "run_id": f.run_id, "skill_version": f.skill_version,
                        "item_key": f.item_key, "outcome": OUTCOME, "reclassified_run_id": f.run_id,
                        "reason": f.auth, "transcript": f.transcript.name,
                        "failure_count": _count(conn, f) if count is None else count})
            finally:
                conn.close()
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    say(f"Reclassified {len(todo)}: {', '.join(f.item_key for f in todo)}", out)
    return 0
