"""What the rematch found, for review before `--apply`: a summary report and a review sheet.

- `data/discovery/rematch_report.md`: counts by match kind and note, listings that change DOI, candidates that
  would lose all their sightings (and how many of those were triaged, shown, labelled or in a Batch API request
  still out), the ranks at which
  title matches were found, requests per service over every pass, and the page hosts that answered or blocked.
- `data/discovery/alert_resolve_review.xlsx` (`alerts review-sheet`): one row per distinct listing title, the rows
  the suspect matches first, then the low ones, then those whose DOI changed; the raw alert first (date, query or author, title, author and venue line, snippet,
  link), then the result (old and new DOI as doi.org links, the new record's title, first author, year, venue
  and type, match, confidence, note, and the preprint DOI it replaced). Never the hand-edited `backlog_match_review.xlsx`.
Both only read the store.
"""

import json
import sqlite3
from collections import Counter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .cache import RESOLVE_RECORD
from .match import IGNORED, candidate_from_json
from .confidence import LOW, SUSPECT, TIERS
from .matching import KINDS, row_title_id
from .rematch import counts, pending_batch_ids
from .xlsx import Cell, write_xlsx

REPORT_FILE = "rematch_report.md"
SHEET_FILE = "alert_resolve_review.xlsx"
PROTECTED = "backlog_match_review.xlsx"       # the hand-edited sheet: never written
_FIRST = {SUSPECT: 0, LOW: 1}                  # sheet order: suspects, lows, DOI changes, the rest
HEADER = ("alert date", "alert query or author", "raw alert title", "raw author and venue line", "raw snippet",
          "link", "old DOI", "new DOI", "new record title", "new first author", "new year", "new venue", "new type",
          "match", "confidence", "note", "preprint DOI replaced")
WIDTHS = (11, 24, 50, 36, 50, 30, 26, 26, 50, 16, 8, 26, 16, 12, 11, 30, 26)

# The cache's record, or the listing's where the tidy cleared the cache's equal copy (cache.RESOLVE_RECORD).
_JOINED = f"""
SELECT l.msg_uid, l.idx, l.alert_date, l.alert_query, l.raw_title, l.raw_authors_venue, l.raw_snippet,
       l.resolved_url, l.doi AS old_doi, l.cand_id, l.match AS old_match,
       r.match, r.doi, {RESOLVE_RECORD} AS record, r.match_note, r.rank, r.preprint_doi, r.asked_at, r.confidence
FROM alert_resolve r JOIN alert_listings l USING (msg_uid, idx)
"""


def _doi_link(doi: Optional[str]) -> Cell:
    return (doi, f"https://doi.org/{doi}") if doi else None


def sheet_rows(conn: sqlite3.Connection, sample: Optional[int] = None) -> List[List[Cell]]:
    """One row per distinct title (the first listing of it): suspect matches, then low ones, then DOI changes,
    then the rest. With `sample`, only the `sample` listings asked last (a trial's rows)."""
    sql = _JOINED + (" WHERE r.rowid IN (SELECT rowid FROM alert_resolve ORDER BY asked_at DESC LIMIT ?)"
                     if sample else "") + " ORDER BY l.alert_date DESC, l.msg_uid, l.idx"
    rows = conn.execute(sql, (sample,) if sample else ()).fetchall()
    seen: Dict[str, Tuple[int, List[Cell]]] = {}
    for r in rows:
        tid = row_title_id(r)
        if tid in seen:
            continue
        cand = candidate_from_json(r["record"]) if r["record"] else None
        first = (cand.authors[0].get("family") if cand and cand.authors else None) or None
        changed = (r["old_doi"] or None) != (r["doi"] or None) or (r["old_match"] == IGNORED) != (r["match"] == IGNORED)
        seen[tid] = (_FIRST.get(r["confidence"], 2 if changed else 3), [
            (r["alert_date"] or "")[:10], r["alert_query"], r["raw_title"], r["raw_authors_venue"], r["raw_snippet"],
            (r["resolved_url"], r["resolved_url"]) if r["resolved_url"] else None, _doi_link(r["old_doi"]),
            _doi_link(r["doi"]), cand.title if cand else None, first, cand.year if cand else None,
            cand.venue if cand else None, cand.work_type if cand else None, r["match"], r["confidence"],
            r["match_note"],
            _doi_link(r["preprint_doi"])])
    # A stable sort: within a group, the newest alert first as read.
    return [row for _, row in sorted(seen.values(), key=lambda item: item[0])]


def write_sheet(conn: sqlite3.Connection, data_dir: Path, sample: Optional[int] = None) -> Tuple[Path, int]:
    path = data_dir / "discovery" / SHEET_FILE
    assert path.name != PROTECTED
    rows = sheet_rows(conn, sample)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_xlsx(path, HEADER, rows, widths=WIDTHS)
    return path, len(rows)


def _losers(conn: sqlite3.Connection) -> Tuple[int, Counter]:
    """Candidates whose every sighting is an alert sighting whose listings all change paper: (how many, of those
    how many were triaged, shown, labelled or out in a Batch API request)."""
    moving: Dict[int, set] = {}
    staying: set = set()
    for r in conn.execute("SELECT l.cand_id, l.msg_uid, l.doi AS old, r.doi AS new, l.match AS om, r.match AS nm "
                          "FROM alert_listings l JOIN alert_resolve r USING (msg_uid, idx) WHERE l.cand_id IS NOT NULL"):
        changes = (r["old"] or None) != (r["new"] or None) or (r["om"] == IGNORED) != (r["nm"] == IGNORED)
        (moving.setdefault(int(r["cand_id"]), set()).add(r["msg_uid"]) if changes
         else staying.add((int(r["cand_id"]), r["msg_uid"])))
    out, judged = 0, Counter[str]()
    # Apply keeps a candidate in a Batch API request still out too, since its verdict would come back to nothing.
    pending = pending_batch_ids(conn)
    for cid, msgs in moving.items():
        sightings = conn.execute("SELECT feed, detail FROM sightings WHERE cand_id = ?", (cid,)).fetchall()
        kept = [s for s in sightings if s["feed"] != "scholar_alert" or s["detail"] not in msgs
                or (cid, s["detail"]) in staying]
        if kept:
            continue
        out += 1
        for table, name in (("triage", "triaged"), ("shown", "shown"), ("labels", "labelled")):
            if conn.execute(f"SELECT 1 FROM {table} WHERE cand_id = ? LIMIT 1", (cid,)).fetchone():
                judged[name] += 1
        if cid in pending:
            judged["pending"] += 1
    return out, judged


def _table(head: Tuple[str, str], rows: List[Tuple[Any, Any]]) -> List[str]:
    return [f"| {head[0]} | {head[1]} |", "|---|---:|", *[f"| {a} | {b:,} |" for a, b in rows], ""]


def report_text(conn: sqlite3.Connection) -> str:
    done, total = counts(conn)
    kinds = Counter(r[0] for r in conn.execute("SELECT match FROM alert_resolve"))
    tiers = Counter(r[0] for r in conn.execute("SELECT confidence FROM alert_resolve WHERE confidence IS NOT NULL"))
    notes = Counter(r[0] or "" for r in conn.execute("SELECT match_note FROM alert_resolve"))
    ranks = Counter("1-3" if r[0] <= 3 else "4-10" for r in conn.execute(
        "SELECT rank FROM alert_resolve WHERE rank IS NOT NULL"))
    change = conn.execute("SELECT COUNT(*), SUM(l.doi IS NULL), SUM(r.doi IS NULL) FROM alert_listings l "
                          "JOIN alert_resolve r USING (msg_uid, idx) WHERE l.doi IS NOT r.doi").fetchone()
    swapped = int(conn.execute("SELECT COUNT(*) FROM alert_resolve WHERE preprint_doi IS NOT NULL").fetchone()[0])
    lose, judged = _losers(conn)
    services: Counter = Counter()
    answered: Counter = Counter()
    blocked: Counter = Counter()
    passes = conn.execute("SELECT * FROM alert_resolve_runs ORDER BY started").fetchall()
    for p in passes:
        data = json.loads(p["counts"] or "{}")
        services.update(data.get("services") or {})
        answered.update(data.get("pages_answered") or {})
        blocked.update(data.get("pages_blocked") or {})
    lines = ["# Alert rematch report", "",
             f"Listings resolved: {done:,} of {total:,}; passes {len(passes)}.", "",
             "## By match kind", "", *_table(("match", "listings"), [(k, kinds.get(k, 0)) for k in KINDS]),
             "## By confidence", "", *_table(("confidence", "listings"), [(t, tiers.get(t, 0)) for t in TIERS]),
             "## By note", "", *_table(("note", "listings"), notes.most_common()),
             "## Changes", "",
             f"- Listings whose DOI changes: {int(change[0] or 0):,} (no DOI before: {int(change[1] or 0):,}; "
             f"no DOI now: {int(change[2] or 0):,}).",
             f"- Preprints replaced by their published version: {swapped:,}.",
             f"- Candidates that would lose all their sightings: {lose:,}; of those triaged {judged['triaged']:,}, "
             f"shown {judged['shown']:,}, labelled {judged['labelled']:,}, in a Batch API request still out "
             f"{judged['pending']:,} (these are kept).", "",
             "## Title matches by rank", "", *_table(("rank", "listings"), sorted(ranks.items())),
             "## Requests per service", "", *_table(("service", "requests"), sorted(services.items())),
             "## Article page hosts", "",
             *_table(("host answered", "pages"), sorted(answered.items())),
             *_table(("host blocked", "pages"), sorted(blocked.items()))]
    return "\n".join(lines).rstrip("\n") + "\n"


def write_report(conn: sqlite3.Connection, data_dir: Path) -> Path:
    path = data_dir / "discovery" / REPORT_FILE
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(report_text(conn), encoding="utf-8")
    return path


__all__ = ["HEADER", "REPORT_FILE", "SHEET_FILE", "report_text", "sheet_rows", "write_report", "write_sheet"]
