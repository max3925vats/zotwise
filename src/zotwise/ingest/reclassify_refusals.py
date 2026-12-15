"""`zotwise ingest reclassify-refusals`: the one-time correction that moves refused sessions out of failures.

Before the refused outcome existed, a session stopped by Anthropic's safety check was counted as a failure. For
every failed paper line in the run log whose session transcript shows a refusal (the injected safety-classifier
message or a refusal fallback event, `transcript.Transcript.refusal`), the failure moves to the refusal count of
that skill version and the model requested: the failure count drops by one, the refusal count rises by one, the
holds are recomputed under the hold rules (a failure hold stays only with two failures left and the flag still set;
a refusal hold from the third refusal), and the line's `extractions` row reads refused. One run log line is
appended per reclassified failure (outcome `reclassified_refusal`); earlier run log lines are never changed.

Transcripts are matched to failed lines by time as in `reclassify.py` (the usage-limit correction). Safe to run
twice the same way: the state change and a marker in `meta` commit together, the run log line comes after, and a
second run skips what is logged and writes only a missing line.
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
from .extract import utc_iso
from .reclassify import SLACK, _ended, _log_lines, _when
from .report import append_log
from .transcript import read_transcript

logger = logging.getLogger(__name__)
OUTCOME = "reclassified_refusal"


@dataclass(frozen=True)
class Found:
    """One failure that was a refusal."""

    item_key: str
    skill_version: str
    model: str               # the model requested, whose refusal count it joins
    run_id: str              # the run in which the paper failed
    transcript: Path
    refusal: str

    @property
    def marker(self) -> str:
        return f"reclassified_refusal:{self.item_key}:{self.skill_version}:{self.run_id}"


def _refusal_transcripts(logs: Path, key: str) -> Iterable[Tuple[Path, datetime, str]]:
    """(transcript, session end, refusal line) for each of the paper's transcripts that shows a refusal."""
    for path in sorted(logs.glob(f"{key}.log")) + sorted(logs.glob(f"{key}.*.log")):
        text = path.read_text(encoding="utf-8", errors="replace")
        refusal = read_transcript(text).refusal
        if refusal is not None:
            yield path, _ended(path, text), refusal


def find(cfg: Config) -> List[Found]:
    """Every failed paper line whose session's transcript shows a refusal, in run log order."""
    found: List[Found] = []
    used: set = set()
    for line in _log_lines(cfg.data_dir / "run_log.jsonl"):
        if line.get("type") != "paper" or line.get("outcome") != "failed":
            continue
        key, version = line.get("item_key"), line.get("skill_version")
        start, end = _when(line.get("extracted_at")), _when(line.get("ts"))
        if not key or not version or start is None or end is None:
            continue
        for path, ended, refusal in _refusal_transcripts(cfg.data_dir / "logs" / version, key):
            if path not in used and start - SLACK <= ended <= end + SLACK:
                used.add(path)
                found.append(Found(key, version, line.get("model_requested") or "", line.get("run_id") or "",
                                   path, refusal))
                break
    return found


def _logged(cfg: Config) -> set:
    return {(line.get("item_key"), line.get("skill_version"), line.get("reclassified_run_id"))
            for line in _log_lines(cfg.data_dir / "run_log.jsonl") if line.get("outcome") == OUTCOME}


def _counts(conn, f: Found) -> Tuple[int, int]:
    fail = conn.execute("SELECT count FROM failures WHERE item_key = ? AND skill_version = ?",
                        (f.item_key, f.skill_version)).fetchone()
    ref = conn.execute("SELECT count FROM refusals WHERE item_key = ? AND skill_version = ? AND model = ?",
                       (f.item_key, f.skill_version, f.model)).fetchone()
    return (fail["count"] if fail else 0), (ref["count"] if ref else 0)


def _apply(conn, f: Found) -> Optional[Tuple[int, int]]:
    """Move one failure to the refusal count, with the marker, in one transaction. Returns (failures,
    refusals) after it, or None when the marker was already there (state done by an interrupted run)."""
    if st.get_meta(conn, f.marker) is not None:
        return None
    row = conn.execute("SELECT count, held FROM failures WHERE item_key = ? AND skill_version = ?",
                       (f.item_key, f.skill_version)).fetchone()
    if row is not None:
        count = max(row["count"] - 1, 0)
        # A hold that rested on this failure goes with it; one with two failures left stays (or stays released).
        held = int(bool(row["held"]) and count >= st.HOLD_AFTER)
        conn.execute("UPDATE failures SET count = ?, held = ? WHERE item_key = ? AND skill_version = ?",
                     (count, held, f.item_key, f.skill_version))
    st.record_refusal(conn, f.item_key, f.skill_version, f.model, f.refusal, commit=False)
    conn.execute("UPDATE extractions SET outcome = 'refused', reason = ? WHERE run_id = ? AND item_key = ? "
                 "AND skill_version = ? AND outcome = 'failed'", (f.refusal, f.run_id, f.item_key, f.skill_version))
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?)", (f.marker, utc_iso()))
    conn.commit()
    return _counts(conn, f)


def reclassify_refusals(cfg: Config, out: TextIO, dry_run: bool = False) -> int:
    """List, and unless `dry_run` apply, the reclassifications. Takes the library lock to write."""
    found = find(cfg)
    logged = _logged(cfg)
    todo = [f for f in found if (f.item_key, f.skill_version, f.run_id) not in logged]
    for f in found:
        done = f not in todo
        say(f"{f.item_key}  {f.skill_version}  {f.model}  failed in run {f.run_id}  {f.transcript.name}"
            f"{'  (already reclassified)' if done else ''}\n    {f.refusal}", out)
    papers = sorted({f.item_key for f in todo})
    if dry_run or not todo:
        say(f"{len(todo)} failures of {len(papers)} papers to reclassify"
            f"{' (dry run, nothing changed)' if dry_run else ''}", out)
        return 0
    db = cfg.data_dir / "state.sqlite"
    if not db.exists():
        alert("No state database: nothing to reclassify.", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), "ingest reclassify-refusals", lambda m: say(m, out)):
            conn = st.connect(db)
            try:
                for f in todo:
                    counts = _apply(conn, f) or _counts(conn, f)
                    append_log(cfg.data_dir / "run_log.jsonl", {
                        "type": "paper", "ts": utc_iso(), "run_id": f.run_id, "skill_version": f.skill_version,
                        "item_key": f.item_key, "outcome": OUTCOME, "reclassified_run_id": f.run_id,
                        "model_requested": f.model, "reason": f.refusal, "transcript": f.transcript.name,
                        "failure_count": counts[0], "refusal_count": counts[1]})
            finally:
                conn.close()
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    say(f"Reclassified {len(todo)} failures of {len(papers)} papers: {', '.join(papers)}", out)
    return 0
