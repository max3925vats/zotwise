"""Labels from what gets saved to Zotero: `discovery labels sync`, and the first step of every
real `discovery run`, after the Zotero inventory is refreshed.

- Positive, weight 1, source `zotero_save`: a shown candidate whose DOI is in the inventory, or whose normalised
  title plus first author matches an inventory item added on or after the day it was first shown; also every
  candidate in the library that was never shown (it was in the library when found, so it shows what kind of paper
  gets saved).
- Negative, weight 0.5, source `unsaved`: shown as read (close or adjacent in notes before paper-triage 0.3.0; a
  preprint is any of them), not saved, 28 days or more after it was first shown.
- A listing in a backlog or backfill note never makes that negative, nor sets its first day: thousands are listed in
  one evening, far more than anyone reads in 28 days. A paper also listed in a weekly note is judged by that listing
  and its date alone. An unsaved negative such a paper already has is deleted. Its save is a positive like any other.
- A Reference paper (reference.py) is never a positive: a candidate saved straight into a Reference collection,
  or in the library only through one, is neutral. It gets no label, and an earlier unsaved negative is deleted
  (it was saved after all); a calibration tick stays, being his own answer. Once it moves out of every Reference
  collection (from Pending Imports into a theme, say) it is an ordinary save and turns positive.
- An explore note's listing (`shown` section `explore`) is never a note save, nor the day a paper was first shown:
  explore looks back more widely than the weekly run and must not tune discovery. A paper saved from one is
  positive only by the in-library rule, like any library paper, and leaving one unticked is never a negative.
- A save turns an earlier negative (unsaved, or a tick) positive. Anything never shown, and anything triaged
  `not` (never shown), is never a label. Calibration ticks are read by backlog/calibrate.py,
  after this sync, in `discovery labels sync`.

A positive is never taken back by a later sync: a paper removed from Zotero keeps its label.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..console import cut
from .reference import learning
from .store import _surname, mark_in_library, normalize_doi, title_key

POS, NEG = "pos", "neg"
SAVE, UNSAVED, TICK = "zotero_save", "unsaved", "tick"
POS_WEIGHT, UNSAVED_WEIGHT = 1.0, 0.5
UNSAVED_AFTER_DAYS = 28
# `shown.section` values a candidate is listed under; Could not triage is never an unsaved negative.
CLOSE, ADJACENT, PREPRINT, NOT_TRIAGED = "close", "adjacent", "preprint", "could_not_triage"
# From paper-triage 0.3.0 the verdict is read or not; notes written before it have Close and Adjacent sections.
READ = "read"
# Verdicts that mean he would read the paper: `read`, and `close` from before 0.3.0 (an old `adjacent` counts as not).
READ_LIKE = (CLOSE, READ)
READ_LIKE_SQL = "('close', 'read')"
NOT = "not"
# Verdicts that mean he would not: `not`, and `adjacent` from before 0.3.0.
NOT_LIKE_SQL = "('adjacent', 'not')"
ALERTS = "scholar_alert"       # From your Scholar Alerts: read items found only by alerts
BACKLOG = "backlog"             # a backlog note by hub: read items
BACKFILL = "backfill"           # a backfill note by hub: the same
TOP_NOT = "top_not"             # the highest-scored papers triage passed over: shown, never an unsaved negative
EXPLORE = "explore"             # an explore note's papers: listed, but never a note save (see above)
VERDICT_SECTIONS = (READ, CLOSE, ADJACENT, PREPRINT, ALERTS)
# Listed in bulk, so unread is not unwanted: these count for a save, never for an unsaved negative.
BULK_SECTIONS = (BACKLOG, BACKFILL)


@dataclass
class LabelStats:
    """What one sync found: labels by kind afterwards, and the candidates it made positive."""
    by_kind: Dict[str, int] = field(default_factory=dict)       # "pos zotero_save", "neg unsaved", ...
    new_positive: List[sqlite3.Row] = field(default_factory=list)
    new_negative: int = 0
    flipped: int = 0                                            # negatives turned positive by a save
    cleared: int = 0                                            # unsaved negatives deleted by a Reference save
    dropped: int = 0                                            # and those only a backlog or backfill listing gave

    def lines(self) -> List[str]:
        kinds = ", ".join(f"{k} {n}" for k, n in sorted(self.by_kind.items())) or "none"
        out = [f"Labels: {kinds}",
               f"  new since the last sync: positive {len(self.new_positive)} (of them {self.flipped} were negative), "
               f"unsaved negative {self.new_negative}"
               + (f", unsaved negative cleared by a Reference save {self.cleared}" if self.cleared else "")
               + (f", unsaved negative of papers listed only in backlog or backfill notes deleted {self.dropped}"
                  if self.dropped else "")]
        rows = [f"  + {' '.join((r['title'] or '').split())} "
                f"({'https://doi.org/' + r['doi'] if r['doi'] else 'no DOI'})" for r in self.new_positive]
        return out + cut(rows)


def _day(value: Optional[str]) -> Optional[date]:
    """The date part of an ISO date or timestamp; None when absent or unreadable."""
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def added_by_key(items: Iterable[Dict[str, Any]]) -> Tuple[Dict[str, Optional[date]], Dict[str, Optional[date]]]:
    """Library DOI -> the day its item was added, and title key -> the same; the earliest when two items share one."""
    by_doi: Dict[str, Optional[date]] = {}
    by_key: Dict[str, Optional[date]] = {}
    for item in items:
        added = _day(item.get("date_added"))
        doi = normalize_doi(item.get("doi"))
        key = title_key(item.get("title"), (item.get("first_author") or {}).get("last"))
        for target, k in ((by_doi, doi), (by_key, key)):
            if k is None:
                continue
            have = target.get(k)
            target[k] = added if have is None or (added is not None and added < have) else have
    return by_doi, by_key


@dataclass
class _Shown:
    """Where a paper was listed, explore notes left out."""
    first: date                                     # any listing: a save is matched from this day on
    weekly: Optional[date] = None                   # weekly notes only: the unsaved negative's first day
    sections: Set[str] = field(default_factory=set)  # the weekly notes' sections
    bulk: bool = False                              # listed in a backlog or backfill note


def _first_shown(conn: sqlite3.Connection) -> Dict[int, _Shown]:
    """cand_id -> its listings; explore notes left out, so a paper listed only there is judged by the in-library
    rule."""
    out: Dict[int, _Shown] = {}
    for r in conn.execute("SELECT cand_id, note_date, section FROM shown WHERE section IS NOT ?", (EXPLORE,)):
        day = _day(r["note_date"])
        if day is None:
            continue
        got = out.setdefault(int(r["cand_id"]), _Shown(day))
        got.first = min(got.first, day)
        if r["section"] in BULK_SECTIONS:
            got.bulk = True
        else:
            got.weekly = day if got.weekly is None else min(got.weekly, day)
            got.sections.add(r["section"])
    return out


def _saved(row: sqlite3.Row, first: date, by_doi: Dict[str, Optional[date]],
           by_key: Dict[str, Optional[date]]) -> bool:
    """A shown candidate is saved when its DOI is in the library, or its title key matches an item added on or after
    the day it was first shown (an older item with that title is another paper, or was matched before)."""
    if row["doi"] and row["doi"] in by_doi:
        return True
    key = row["title_key"] or title_key(row["title"], _surname(json.loads(row["authors"] or "[]")))
    added = by_key.get(key) if key else None
    return added is not None and added >= first


def _in(row: sqlite3.Row, by_doi: Dict[str, Optional[date]], by_key: Dict[str, Optional[date]]) -> bool:
    """The candidate matches one of these library items, by DOI or title key (any day)."""
    if row["doi"] and row["doi"] in by_doi:
        return True
    key = row["title_key"] or title_key(row["title"], _surname(json.loads(row["authors"] or "[]")))
    return key is not None and key in by_key


def sync_labels(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime) -> LabelStats:
    """Writes the labels table from the inventory and the `shown` rows; returns what changed."""
    mark_in_library(conn, items)
    by_doi, by_key = added_by_key(learning(items))
    any_doi, any_key = added_by_key(items)
    shown = _first_shown(conn)
    before = {int(r["cand_id"]): (r["label"], r["source"]) for r in conn.execute("SELECT * FROM labels")}
    stamp, today = now.isoformat(), now.astimezone().date()
    stats = LabelStats()
    writes: List[Tuple[int, str, float, str, str]] = []
    clears: List[Tuple[int]] = []
    drops: List[Tuple[int]] = []
    rows = conn.execute("SELECT cand_id, doi, title, authors, title_key, in_library FROM candidates").fetchall()
    for row in rows:
        cid = int(row["cand_id"])
        had = before.get(cid)
        if cid in shown:
            was = shown[cid]
            if _saved(row, was.first, by_doi, by_key):
                label = (POS, POS_WEIGHT, SAVE)
            elif _saved(row, was.first, any_doi, any_key):
                # Saved, but only into a Reference collection: neutral, so "not saved" no longer holds.
                if had == (NEG, UNSAVED):
                    clears.append((cid,))
                continue
            elif (was.weekly is not None and was.sections & set(VERDICT_SECTIONS)
                  and today - was.weekly >= timedelta(days=UNSAVED_AFTER_DAYS)):
                label = (NEG, UNSAVED_WEIGHT, UNSAVED)
            else:
                if was.bulk and had == (NEG, UNSAVED):
                    drops.append((cid,))        # from when a backlog listing still counted
                continue
        elif row["in_library"] and _in(row, by_doi, by_key):
            label = (POS, POS_WEIGHT, SAVE)
        else:
            continue
        if had is not None and had[0] == POS:
            continue                    # a positive stays; a negative is never written over a save
        if had is not None and label[0] == NEG:
            continue                    # an earlier negative (unsaved or a tick) is kept as written
        writes.append((cid, *label, stamp))
        if label[0] == POS:
            stats.new_positive.append(row)
            stats.flipped += had is not None
        else:
            stats.new_negative += 1
    conn.executemany("INSERT OR REPLACE INTO labels (cand_id, label, weight, source, time) VALUES (?,?,?,?,?)", writes)
    conn.executemany("DELETE FROM labels WHERE cand_id = ? AND source = 'unsaved'", clears + drops)
    stats.cleared, stats.dropped = len(clears), len(drops)
    conn.commit()
    stats.by_kind = {f"{r[0]} {r[1]}": int(r[2]) for r in
                     conn.execute("SELECT label, source, COUNT(*) FROM labels GROUP BY label, source")}
    return stats
