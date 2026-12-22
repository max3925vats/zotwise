"""The steps of a real `discovery run` around the feeds and triage, and
`discovery labels sync`.

A real run, under the library and discovery locks (command.py):
1. refresh the Zotero inventory, as ingest does (Zotero's local API; nothing is written to Zotero);
2. labels sync (labels.py), then update past notes (pastnotes.py);
3. the feeds, store, enrichment and scoring (run.py), recorded as kind `run`;
4. triage (triage/);
5. the Sunday note (note.py);
6. the note, the labels and the past-note counts go into the run's `runs` row, which scripts/discovery_report.py
   reads for the notification, and the run's last line gives its outcome in parts (outcome.py): the feeds, the
   triage and the note, since the `runs` row's own outcome only speaks for the feeds.
"""

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

from ..config import Config
from ..console import alert, say
from ..lock import BOTH, LockHeld, locks
from ..exit_codes import EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE as EXIT_ZOTERO
from ..zotero.api import PAGE_SIZE, Fetch, InventoryUnstable, ZoteroUnreachable, http_fetch
from ..zotero.command import _write_json
from ..zotero.inventory import build_inventory, previous_attachments
from .backlog_index import refresh_indexes
from .labels import LabelStats, added_by_key, sync_labels
from .note import write_note
from .outcome import good_run, run_outcome
from .pastnotes import MoveStats, update_past_notes
from .queue import due_now
from .store import open_store, store_path
from .triage.store import ensure_tables
from .backlog.calibrate import tick_labels
from .reference import CollectionError, from_inventory



class InventoryError(Exception):
    """Zotero's local API did not answer or refused a stable read, or a setting is missing: nothing was written.
    Or the new snapshot was written but lacks a collection discovery_reference_collections names: the snapshot
    stays, as any refresh leaves it. `code` is the exit the
    command gives: 2 only when Zotero did not answer; a library that moved while it was read, a missing setting
    or an unknown Reference collection is an error like any other (1), since Zotero answered or was never asked."""

    def __init__(self, message: str, code: int = EXIT_STOP) -> None:
        super().__init__(message)
        self.code = code


def refresh_inventory(cfg: Config, fetch: Optional[Fetch] = None) -> List[Dict[str, Any]]:
    """Reads the library through Zotero's local API and writes inventory.json, as ingest does; returns the items,
    the Reference ones flagged (reference.py).

    Raises:
        InventoryError: no zotero_api or zotero_data_dir in config, Zotero not answering, the library moving, or
            a Reference collection name that is unknown or ambiguous.
    """
    if not cfg.zotero_api or not cfg.zotero_data_dir:
        raise InventoryError("config.toml needs zotero_api and zotero_data_dir to read the library")
    path = cfg.zotero_out_dir / "inventory.json"
    try:
        inventory = build_inventory(fetch or http_fetch, cfg.zotero_api, cfg.zotero_data_dir, PAGE_SIZE,
                                    previous_attachments(path))
    except InventoryUnstable as exc:
        raise InventoryError(f"Zotero library read failed, nothing written: {exc}") from exc
    except ZoteroUnreachable as exc:
        raise InventoryError(f"Zotero library read failed, nothing written: {exc}", EXIT_ZOTERO) from exc
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(path, inventory)
    try:
        return from_inventory(cfg.discovery_reference_collections, inventory)
    except CollectionError as exc:
        raise InventoryError(f"discovery_reference_collections: {exc}") from exc


@dataclass
class Before:
    """What the steps before the feeds did."""
    labels: LabelStats
    moves: MoveStats


def before_feeds(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
                 out: Optional[TextIO]) -> Before:
    """Labels sync, then past notes."""
    labels = sync_labels(conn, items, now)
    for line in labels.lines():
        say(line, out)
    by_doi, _ = added_by_key(items)
    moves = update_past_notes(conn, cfg.vault_root, by_doi, now.astimezone().date())
    for line in moves.lines():
        say(line, out)
    refresh_indexes(cfg, conn, now)
    return Before(labels, moves)


def record_counts(conn: sqlite3.Connection, run_id: str, extra: Dict[str, Any]) -> None:
    """Merges `extra` into the run's `runs.counts`."""
    row = conn.execute("SELECT counts FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    if row is None:
        return
    counts = json.loads(row[0]) if row[0] else {}
    counts.update(extra)
    conn.execute("UPDATE runs SET counts = ? WHERE run_id = ?", (json.dumps(counts), run_id))
    conn.commit()


def _triaged(conn: sqlite3.Connection, run_id: str) -> int:
    return int(conn.execute("SELECT COUNT(DISTINCT cand_id) FROM triage WHERE run_id = ?", (run_id,)).fetchone()[0])


def _counts_after(before: "Before") -> Dict[str, Any]:
    return {"labels": {"by_kind": before.labels.by_kind, "new_positive": len(before.labels.new_positive),
                       "new_negative": before.labels.new_negative},
            "past_notes": {"moved": before.moves.moved, "notes_changed": before.moves.notes_changed,
                           "missing": [list(m) for m in before.moves.missing]}}


def _triage_record(cfg: Config, conn: sqlite3.Connection, run_id: str, code: int, stopped: str,
                   skipped: str = "") -> Dict[str, Any]:
    """What triage did, for the run's `runs` row: how many verdicts this run stored and how many papers are still
    due after it (None when that cannot be told), so a stop reads "72 of 310" and not only "stopped"."""
    return {"code": code, "stopped": stopped, **({"skipped": skipped} if skipped else {}),
            "triaged": _triaged(conn, run_id), "due_after": due_now(cfg, conn)}


def _outcome_line(conn: sqlite3.Connection, run_id: str, counts: Dict[str, Any], out: Optional[TextIO]) -> None:
    """The run's last line: its outcome in parts, so feeds "ok" never reads as the whole run done."""
    row = conn.execute("SELECT outcome FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    say(f"Outcome: {run_outcome(row[0] if row else None, counts)['text']}", out)


def hand_stop_next(feeds_outcome: Optional[str]) -> str:
    """What to run after a run that stopped before its note. The weekly window moves when the feeds finished, all
    or some (ok or partial, run.py `last_ok_start`), so the line says so only then."""
    if good_run(feeds_outcome):
        stored = "the fetched papers are stored and the window moved"
    else:
        stored = (f"the window did not move ({feeds_outcome or 'the feeds did not finish'}), so the next run fetches "
                  "it again; what was fetched is stored")
    return f"{stored}; run `zotwise discovery triage` later, then `zotwise discovery note`"


def hand_stop(cfg: Config, conn: sqlite3.Connection, run_id: str, before: "Before", triage_code: int,
              triage_stopped: str, out: Optional[TextIO]) -> int:
    """A run that stops before its note: by hand at a usage cap, or a scheduled run whose locks another run still
    held after its usage wait (exit 5). Its results go in its `runs` row, no note is written, one line says what to
    run next and the last gives the outcome in parts. Returns the stop's exit code.

    After a lock give-up the run holds no lock here: it writes only its own `runs` row (one short transaction,
    under the store's busy timeout), never the note, which waits for `discovery note` under the locks."""
    ensure_tables(conn)          # a stop before the first session has not made the triage tables yet
    row = conn.execute("SELECT counts, outcome FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    counts = json.loads(row[0]) if row and row[0] else {}
    counts["triage"] = _triage_record(cfg, conn, run_id, triage_code, triage_stopped)
    counts.update(_counts_after(before))
    conn.execute("UPDATE runs SET counts = ? WHERE run_id = ?", (json.dumps(counts), run_id))
    conn.commit()
    head = f"Stopped: {triage_stopped}" if triage_code == EXIT_LOCK else f"Stopped at a usage cap ({triage_stopped})"
    alert(f"{head}; no note written; {hand_stop_next(row[1] if row else None)}", out)
    _outcome_line(conn, run_id, counts, out)
    return triage_code


def after_triage(cfg: Config, conn: sqlite3.Connection, run_id: str, now: datetime, before: Before,
                 code: int, triage_code: int, triage_stopped: str, out: Optional[TextIO], skipped: str = "",
                 after_note: Optional[Callable[[], None]] = None) -> int:
    """Writes the note and records the run's results in its `runs` row; returns the run's exit code. `skipped`:
    the line saying triage was skipped at a usage cap, in the note's footer and the notification. `after_note` runs
    once the note is saved and before the outcome line, so that line stays the run's last."""
    row = conn.execute("SELECT counts FROM runs WHERE run_id = ?", (run_id,)).fetchone()
    counts = json.loads(row[0]) if row and row[0] else {}
    ensure_tables(conn)          # a first run that skipped triage has not made the triage tables yet
    counts["triage"] = _triage_record(cfg, conn, run_id, triage_code, triage_stopped, skipped)
    note = write_note(cfg, conn, run_id, now.astimezone().date(), counts, _triaged(conn, run_id))
    c = note.counts
    say(f"Note: {note.rel}: read {c['read']}, preprints {c['preprint']}, "
        f"could not triage {c['could_not_triage']}", out)
    counts.update({"note": {"file": note.rel, "name": note.name, **c}, **_counts_after(before)})
    conn.execute("UPDATE runs SET counts = ? WHERE run_id = ?", (json.dumps(counts), run_id))
    conn.commit()
    if after_note is not None:
        after_note()
    _outcome_line(conn, run_id, counts, out)
    return triage_code or code


def labels_command(cfg: Config, run_id: str, out: Optional[TextIO], fetch: Optional[Fetch] = None) -> int:
    """`discovery labels sync`: refresh the inventory and write the labels, under the lock (stops at once on a
    held lock, as the other commands run by hand)."""
    try:
        with locks(cfg.data_dir, BOTH, f"discovery labels sync {run_id}", lambda m: say(m, out)):
            try:
                items = refresh_inventory(cfg, fetch)
            except InventoryError as exc:
                alert(str(exc), out)
                return exc.code
            conn = open_store(store_path(cfg.data_dir))
            try:
                say(f"discovery labels sync: {len(items)} library items", out)
                now = datetime.now().astimezone()
                for line in sync_labels(conn, items, now).lines():
                    say(line, out)
                # The newest backlog calibration note's ticks.
                for line in tick_labels(conn, cfg, now).lines():
                    say(line, out)
            finally:
                conn.close()
            return 0
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
