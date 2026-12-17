"""`discovery alerts confidence`: the confidence flag for listings matched before it existed. No network.

- `--dry-run`: the tier counts the stored matches would get, per table (the listings, the rematch cache); writes
  nothing.
- `--fill`: stores the flag on every matched listing and cached rematch result, under the discovery lock. It
  changes no match: a stored match rated suspect keeps its paper and is only flagged, so it shows first on the
  review sheet; only a match made from now on is left unmatched for being a suspect.
"""

import sqlite3
from collections import Counter
from typing import Any, Dict, List, Optional, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ...lock import DISCOVERY, run_locked
from ..store import open_store, open_store_readonly, store_path
from .cache import RESOLVE_RECORD
from .confidence import confidence, rank_of, tiers_text
from .match import MATCHED_KINDS, candidate_from_json

NAME = "discovery alerts confidence"
TABLES = ("alert_listings", "alert_resolve")
_MARKS = ", ".join("?" * len(MATCHED_KINDS))


def _rows(conn: sqlite3.Connection, table: str) -> List[sqlite3.Row]:
    if table == "alert_listings":
        sql = ("SELECT msg_uid, idx, match, record, match_note, NULL AS rank, raw_title, raw_authors_venue, confidence "
               f"FROM alert_listings WHERE match IN ({_MARKS}) AND record IS NOT NULL")
    else:
        # The cache's record, or the listing's where the tidy cleared the cache's equal copy.
        sql = (f"SELECT r.msg_uid, r.idx, r.match, {RESOLVE_RECORD} AS record, r.match_note, r.rank, l.raw_title, "
               "l.raw_authors_venue, r.confidence FROM alert_resolve r JOIN alert_listings l USING (msg_uid, idx) "
               f"WHERE r.match IN ({_MARKS}) AND {RESOLVE_RECORD} IS NOT NULL")
    return conn.execute(sql, MATCHED_KINDS).fetchall()


def rate(conn: sqlite3.Connection, table: str) -> Tuple[Counter, List[Tuple[str, str, int]]]:
    """(tier counts, the rows whose stored flag differs: (tier, msg_uid, idx))."""
    tiers: Counter = Counter()
    changes: List[Tuple[str, str, int]] = []
    for r in _rows(conn, table):
        rank = r["rank"] if r["rank"] is not None else rank_of(r["match_note"])
        tier = confidence(r, candidate_from_json(r["record"]), r["match"], rank)
        tiers[tier] += 1
        if tier != r["confidence"]:
            changes.append((tier, r["msg_uid"], r["idx"]))
    return tiers, changes


def fill(conn: sqlite3.Connection, write: bool) -> Dict[str, Tuple[Counter, int]]:
    """Per table: (tier counts, rows whose flag is or would be set). Only `confidence` is ever written."""
    out: Dict[str, Tuple[Counter, int]] = {}
    for table in TABLES:
        try:
            tiers, changes = rate(conn, table)
        except sqlite3.OperationalError:
            continue        # a store from before the rematch cache, or opened read-only before the column
        if write and changes:
            conn.executemany(f"UPDATE {table} SET confidence = ? WHERE msg_uid = ? AND idx = ?", changes)
        out[table] = (tiers, len(changes))
    if write:
        conn.commit()
    return out


def _lines(result: Dict[str, Tuple[Counter, int]], write: bool) -> List[str]:
    label = {"alert_listings": "listings", "alert_resolve": "rematch cache"}
    lines = []
    for table, (tiers, changed) in result.items():
        verb = "set" if write else "would set"
        lines.append(f"  {label[table]}: {sum(tiers.values()):,} matched; {tiers_text(tiers)}; flag {verb} on "
                     f"{changed:,}")
    return lines


def _write(cfg: Config, out: Optional[TextIO]) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        result = fill(conn, write=True)
    finally:
        conn.close()
    say(f"{NAME} --fill: the flag stored, no match changed", out)
    for line in _lines(result, True):
        say(line, out)
    return 0


def confidence_command(cfg: Config, args: Any, out: Optional[TextIO]) -> int:
    fill_it, dry = bool(getattr(args, "fill", False)), bool(getattr(args, "dry_run", False))
    if fill_it == dry:
        alert(f"{NAME}: give --fill or --dry-run", out)
        return 2
    if fill_it:
        return run_locked(cfg.data_dir, (DISCOVERY,), f"{NAME} --fill", lambda: _write(cfg, out),
                          lambda m: alert(m, out))
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert(f"{NAME}: no discovery store yet", out)
        return 1
    try:
        result = fill(conn, write=False)
    finally:
        conn.close()
    if not result:
        alert(f"{NAME}: the store is from before the confidence column; any write to it adds it", out)
        return 1
    say(f"{NAME} (dry run): the tiers the stored matches would get, nothing written", out)
    for line in _lines(result, False):
        say(line, out)
    return 0


def tiers_line(conn: sqlite3.Connection, tag: str) -> str:
    """The account's listings per confidence tier (suspects are left unmatched), and the matches not rated yet."""
    try:
        rows = conn.execute("SELECT l.confidence, l.match FROM alert_listings l JOIN alert_messages m USING (msg_uid) "
                            "WHERE m.account = ?", (tag,)).fetchall()
    except sqlite3.OperationalError:
        return "confidence: not stored yet (a store from before the column)"
    tiers = Counter(r[0] for r in rows if r[0])
    unrated = sum(1 for r in rows if not r[0] and r[1] in MATCHED_KINDS)
    return tiers_text(tiers) + (f"; matched but not rated {unrated} (`alerts confidence --fill`)" if unrated else "")


__all__ = ["NAME", "TABLES", "confidence_command", "fill", "rate", "tiers_line"]
