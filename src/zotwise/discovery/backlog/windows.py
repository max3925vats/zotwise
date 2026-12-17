"""Backlog triage windows, queues and batches in the store.

A window has a source. An `alerts` window is a range of alert dates: a candidate is in it when it is alert
backlog-only and at least one of its backlog sightings comes from a message whose `alert_date` falls in it. A
`backfill` window is a range of publication months: a candidate is in it when it is backfill-only and at least one
of its backfill sightings comes from a run of a month in it (the month in the run id). The same dates under the
two sources are two windows. Each distinct (from, to) is one `backlog_windows`
row; running the same window again continues it. Windows may overlap: a candidate triaged in one is skipped in the
others (it has a triage row under the current prompt hash).

Dates: `YYYY-MM` or `YYYY-MM-DD`, inclusive; `--from YYYY-MM` is the month's first day, `--to YYYY-MM` its last.
An open end (`--from` alone, or neither) is stored as 9999-12-31, so the window is the same row tomorrow; no
alert is dated after today, so it means "to today".
"""

import json
import re
import sqlite3
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import AbstractSet, Any, Iterable, List, Optional, Sequence, Set, Tuple

from ..labels import READ_LIKE
from ..store import BACKFILL_MONTH, NOT_SLIMMED, alert_backlog_only, backfill_only
from ..triage.store import FAILS_TO_GIVE_UP
from .harvest import month_bounds

OPEN, STOPPED, CHECKING, DONE = "open", "stopped", "checking", "done"
ALERTS, BACKFILL = "alerts", "backfill"          # a window's source (store schema 6)
RANKED, CHECK = "ranked", "check"
EARLIEST, LATEST = "0001-01-01", "9999-12-31"
_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_MONTH = re.compile(r"^\d{4}-\d{2}$")


class WindowError(ValueError):
    """A --from or --to that is not a date, or a window whose start is after its end."""


def _day(text: str, end: bool) -> str:
    if _MONTH.match(text):
        try:
            first, last = month_bounds(text)
        except ValueError:
            raise WindowError(f"not a month: {text}") from None
        return (last if end else first).isoformat()
    if _DAY.match(text):
        try:
            return date.fromisoformat(text).isoformat()
        except ValueError:
            raise WindowError(f"not a date: {text}") from None
    raise WindowError(f"dates are YYYY-MM or YYYY-MM-DD, not {text!r}")


def normalize(date_from: Optional[str], date_to: Optional[str]) -> Tuple[str, str]:
    """(from, to) as stored: inclusive ISO days, open ends as EARLIEST and LATEST."""
    lo = _day(date_from, False) if date_from else EARLIEST
    hi = _day(date_to, True) if date_to else LATEST
    if lo > hi:
        raise WindowError(f"--from {date_from} is after --to {date_to}")
    return lo, hi


@dataclass
class Window:
    window_id: int
    date_from: str
    date_to: str
    status: str
    stop_score: Optional[float] = None
    check_seed: Optional[int] = None
    recall: List[float] = field(default_factory=list)
    source: str = ALERTS

    @property
    def command(self) -> str:
        """The command that owns the window, for messages: `backlog` or `backfill`."""
        return "backfill" if self.source == BACKFILL else "backlog"

    @property
    def label(self) -> str:
        lo = "start" if self.date_from == EARLIEST else self.date_from
        hi = "today" if self.date_to == LATEST else self.date_to
        return f"{lo} to {hi}"


def _window(row: sqlite3.Row) -> Window:
    return Window(int(row["window_id"]), row["date_from"], row["date_to"], row["status"], row["stop_score"],
                  row["check_seed"], json.loads(row["recall"] or "[]"),
                  row["source"] if "source" in row.keys() else ALERTS)


def _has_source(conn: sqlite3.Connection) -> bool:
    """False on a store before schema 6 opened read-only (status): every window there is an alert window."""
    return any(r[1] == "source" for r in conn.execute("PRAGMA table_info(backlog_windows)"))


def open_window(conn: sqlite3.Connection, lo: str, hi: str, now: datetime, source: str = ALERTS) -> Window:
    """The window's row for this source, created on its first run."""
    conn.execute("INSERT OR IGNORE INTO backlog_windows (date_from, date_to, status, recall, created_at, source) "
                 "VALUES (?, ?, ?, '[]', ?, ?)", (lo, hi, OPEN, now.isoformat(), source))
    conn.commit()
    return _window(conn.execute("SELECT * FROM backlog_windows WHERE date_from = ? AND date_to = ? AND source = ?",
                                (lo, hi, source)).fetchone())


def find_window(conn: sqlite3.Connection, lo: str, hi: str, source: str = ALERTS) -> Optional[Window]:
    """The window's row for this source, or None before its first run; creates nothing."""
    row = conn.execute("SELECT * FROM backlog_windows WHERE date_from = ? AND date_to = ? AND source = ?",
                       (lo, hi, source)).fetchone()
    return None if row is None else _window(row)


def windows(conn: sqlite3.Connection, source: Optional[str] = None) -> List[Window]:
    """Every window, or those of one source, oldest first."""
    if source is None or not _has_source(conn):
        if source not in (None, ALERTS):
            return []
        return [_window(r) for r in conn.execute("SELECT * FROM backlog_windows ORDER BY window_id")]
    return [_window(r) for r in conn.execute("SELECT * FROM backlog_windows WHERE source = ? ORDER BY window_id",
                                             (source,))]


def save_window(conn: sqlite3.Connection, w: Window) -> None:
    conn.execute("UPDATE backlog_windows SET status = ?, stop_score = ?, check_seed = ?, recall = ? "
                 "WHERE window_id = ?", (w.status, w.stop_score, w.check_seed, json.dumps(w.recall), w.window_id))
    conn.commit()


def members(conn: sqlite3.Connection, w: Window) -> Set[int]:
    """Alerts: alert backlog-only candidates with a backlog sighting from a message dated in the window.
    Backfill: backfill-only candidates with a backfill sighting from a month in the window."""
    if w.source == BACKFILL:
        rows = conn.execute(
            f"SELECT DISTINCT g.cand_id FROM sightings g JOIN runs r ON r.run_id = g.run_id WHERE r.kind = 'backfill' "
            f"AND {BACKFILL_MONTH} BETWEEN ? AND ?", (w.date_from[:7], w.date_to[:7]))
        return {int(r[0]) for r in rows} & backfill_only(conn)
    rows = conn.execute(
        "SELECT DISTINCT g.cand_id FROM sightings g JOIN runs r ON r.run_id = g.run_id "
        "JOIN alert_messages m ON m.msg_uid = g.detail WHERE g.feed = 'scholar_alert' "
        "AND r.kind = 'backlog' AND substr(m.alert_date, 1, 10) BETWEEN ? AND ?",
        (w.date_from, w.date_to))
    return {int(r[0]) for r in rows} & alert_backlog_only(conn)


def in_play(conn: sqlite3.Connection, ids: AbstractSet[int], skip: AbstractSet[int]) -> Set[int]:
    """The candidates among `ids` a rank still scores: not in the library and not removed by a cut that is on
    (`skip`), the same test the scorer applies, so a window counts its members the way a rank sees them."""
    ids = set(ids) - set(skip)
    if not ids:
        return set()
    library = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")}
    return ids - library


def ranked_version(conn: sqlite3.Connection, w: Window, skip: AbstractSet[int]) -> Optional[str]:
    """The cold version the window was ranked under: the cold version that scores the most of its members still in
    play (`in_play`; `skip`: the cuts that are on), the newest on a tie. `backlog rank` and `backfill rank` score
    every member in play under the newest cold bar, so after a re-rank that version wins, however many members
    have since been saved to the library or cut (they keep their old scores and would otherwise pin the window to
    the old version); a cold refit with no re-rank leaves the window on its version, and a few members scored
    under a newer bar by another path (an explore pull) do not move it. None when no member in play is scored
    (triage then uses the newest cold bar)."""
    ours = in_play(conn, members(conn, w), skip)
    if not ours:
        return None
    best: Optional[str] = None
    best_n = 0
    for (version,) in conn.execute("SELECT model_version FROM bars WHERE kind = 'cold' "
                                   "GROUP BY model_version ORDER BY MAX(computed_at) DESC").fetchall():
        scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores WHERE model_version = ?", (version,))}
        n = len(scored & ours)
        if n > best_n:          # newest first, so a tie keeps the newer version
            best, best_n = str(version), n
    return best


def ranking(conn: sqlite3.Connection, w: Window, version: str, skip: AbstractSet[int]) -> List[int]:
    """The window's members in play scored under `version`, in the queue's order (highest score first, then
    cand_id), triaged or not: the whole ranking a stop point is a place in."""
    ours = in_play(conn, members(conn, w), skip)
    rows = conn.execute("SELECT cand_id, score FROM scores WHERE model_version = ?", (version,)).fetchall()
    scored = [(int(r[0]), float(r[1] or 0.0)) for r in rows if int(r[0]) in ours]
    return [cid for cid, _ in sorted(scored, key=lambda p: (-p[1], p[0]))]


def stop_share(conn: sqlite3.Connection, w: Window, skip: AbstractSet[int]) -> Optional[float]:
    """Where the window's stop point sits, as the share of its ranking (members in play, under the version the
    stop point was taken in) ranked at or above it. Scores of two cold versions are not on one scale, but a place
    in the ranking is, so a later version is compared by rank against this share (members_above_share). The stop
    point is the last member of the window's last finished ranked batch, the batch that fired the rule; its
    version is the one that batch recorded. None with no such batch or nothing ranked."""
    row = conn.execute("SELECT batch_no, model_version, score_lo FROM backlog_batches WHERE window_id = ? AND kind = ? "
                       "AND done_at IS NOT NULL ORDER BY batch_no DESC LIMIT 1", (w.window_id, RANKED)).fetchone()
    if row is None or not row["model_version"]:
        return None
    last = conn.execute("SELECT cand_id FROM backlog_members WHERE batch_no = ? ORDER BY rank DESC LIMIT 1",
                        (row["batch_no"],)).fetchone()
    order = ranking(conn, w, str(row["model_version"]), skip)
    if last is None or not order:
        return None
    cid = int(last[0])
    if cid in order:
        return (order.index(cid) + 1) / len(order)
    # The stop point's own member has left play since: count the members ranked at or above its score.
    got = conn.execute("SELECT score FROM scores WHERE cand_id = ? AND model_version = ?",
                       (cid, row["model_version"])).fetchone()
    lo = float(got[0]) if got is not None and got[0] is not None else row["score_lo"]
    if lo is None:
        return None
    scores = dict(conn.execute("SELECT cand_id, score FROM scores WHERE model_version = ?", (row["model_version"],)))
    return sum(1 for c in order if float(scores[c] or 0.0) >= float(lo)) / len(order)


def members_above_share(conn: sqlite3.Connection, w: Window, version: str, skip: AbstractSet[int],
                        share: float) -> Set[int]:
    """The members ranked within the top `share` of the window's ranking under `version`, triaged or not: with
    the same order under another scale, the same members as under the version the share was taken in."""
    order = ranking(conn, w, version, skip)
    # A small allowance so a share that was k / n exactly gives back k places over the same n members.
    return set(order[:int(share * len(order) + 1e-9)])


def _in_open_batches(conn: sqlite3.Connection) -> Set[int]:
    return {int(r[0]) for r in conn.execute(
        "SELECT m.cand_id FROM backlog_members m JOIN backlog_batches b USING (batch_no) WHERE b.done_at IS NULL")}


def queue(conn: sqlite3.Connection, w: Window, version: str, phash: str, skip: AbstractSet[int]) -> List[sqlite3.Row]:
    """The window's candidates still to triage, highest score first (the bar is not applied): scored under
    `version`, the one the window was ranked under, so one window's order and stopping rule read one version; not
    in the library, not removed by a cut (`skip`), no triage row under any prompt hash, not failed twice under
    `phash`, and not in a batch still open. A member with no score under `version` waits for a re-rank
    (waiting_rerank)."""
    ids = members(conn, w) - set(skip) - _in_open_batches(conn)
    rows = conn.execute(
        "SELECT c.*, s.score, s.above_bar FROM candidates c JOIN scores s USING (cand_id) "
        f"WHERE s.model_version = ? AND c.in_library = 0 AND {NOT_SLIMMED} "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= ?)", (version, phash, FAILS_TO_GIVE_UP)).fetchall()
    out = [r for r in rows if int(r["cand_id"]) in ids]
    return sorted(out, key=lambda r: (-float(r["score"] or 0.0), int(r["cand_id"])))


# A candidate's text as a rank sees it, so a mark can tell whether the member has gained any since.
_TEXT = "COALESCE(c.title, '') || char(10) || COALESCE(c.abstract, '')"


def mark_unscored(conn: sqlite3.Connection, ids: Iterable[int], version: str, now: datetime) -> None:
    """Records that a rank under `version` tried these members and could not score them, with the text they had.
    No commit."""
    conn.executemany(f"INSERT OR REPLACE INTO rank_unscored (cand_id, model_version, tried_at, text) "
                     f"SELECT c.cand_id, ?, ?, {_TEXT} FROM candidates c WHERE c.cand_id = ?",
                     [(version, now.isoformat(), int(i)) for i in ids])


def unscored_marks(conn: sqlite3.Connection, version: str) -> Set[int]:
    """The candidates a rank under `version` tried and could not score, and whose title and abstract are still
    what they were then: one that gained text since could be scored now, so it waits for a rank again."""
    try:
        return {int(r[0]) for r in conn.execute(
            f"SELECT u.cand_id FROM rank_unscored u JOIN candidates c USING (cand_id) "
            f"WHERE u.model_version = ? AND u.text IS {_TEXT}", (version,))}
    except sqlite3.OperationalError:
        return set()        # a store from before the table, opened read-only (status)


def _unscored(conn: sqlite3.Connection, w: Window, version: Optional[str], skip: AbstractSet[int]) -> Set[int]:
    """The window's members still to triage (in play, no triage row) with no score under `version`."""
    if version is None:
        return set()
    ids = in_play(conn, members(conn, w), skip)
    if not ids:
        return set()
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores WHERE model_version = ?", (version,))}
    triaged = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM triage")}
    return ids - scored - triaged


def unscored_split(conn: sqlite3.Connection, w: Window, version: Optional[str],
                   skip: AbstractSet[int]) -> Tuple[int, int]:
    """(waiting_rerank, could_not_score) from one pass over the store: the screens that show both use this."""
    if version is None:
        return 0, 0
    left, marks = _unscored(conn, w, version, skip), unscored_marks(conn, version)
    return len(left - marks), len(left & marks)


def waiting_rerank(conn: sqlite3.Connection, w: Window, version: Optional[str], skip: AbstractSet[int]) -> int:
    """The window's members still to triage that have no score under `version` and that no rank under it has
    tried: the queue leaves them out until `backlog rank` or `backfill rank` scores them, so the lines count them
    rather than drop them without a word, and the window stays open for them."""
    if version is None:
        return 0
    return len(_unscored(conn, w, version, skip) - unscored_marks(conn, version))


def could_not_score_ids(conn: sqlite3.Connection, w: Window, version: Optional[str],
                        skip: AbstractSet[int]) -> Set[int]:
    """The window's members still to triage that a rank under `version` tried and could not score (nothing to
    embed): never triaged, and no reason to keep the window open, since another rank would fail the same way.
    Ids, so a count over windows that overlap can take each paper once."""
    if version is None:
        return set()
    return _unscored(conn, w, version, skip) & unscored_marks(conn, version)


def could_not_score(conn: sqlite3.Connection, w: Window, version: Optional[str], skip: AbstractSet[int]) -> int:
    """How many of the window's members could not be scored (could_not_score_ids)."""
    return len(could_not_score_ids(conn, w, version, skip))


@dataclass
class Batch:
    batch_no: int
    window_id: int
    kind: str
    size: int
    route: str
    done: bool


def open_batch(conn: sqlite3.Connection, w: Window) -> Optional[Batch]:
    """The window's batch begun and not finished (a stop or a crash), if any."""
    row = conn.execute("SELECT * FROM backlog_batches WHERE window_id = ? AND done_at IS NULL ORDER BY batch_no "
                       "LIMIT 1", (w.window_id,)).fetchone()
    if row is None:
        return None
    return Batch(int(row["batch_no"]), w.window_id, row["kind"], int(row["size"]), row["route"] or "", False)


def new_batch(conn: sqlite3.Connection, w: Window, kind: str, rows: Sequence[Any], run_id: str, phash: str,
              version: str, route: str, now: datetime) -> Batch:
    scores = [float(r["score"]) for r in rows if r["score"] is not None]
    cur = conn.execute(
        "INSERT INTO backlog_batches (window_id, kind, run_id, prompt_hash, model_version, size, score_hi, score_lo, "
        "route, usd, started_at) VALUES (?,?,?,?,?,?,?,?,?,0,?)",
        (w.window_id, kind, run_id, phash, version, len(rows), max(scores, default=None), min(scores, default=None),
         route, now.isoformat()))
    batch_no = int(cur.lastrowid or 0)
    conn.executemany("INSERT INTO backlog_members (batch_no, cand_id, rank) VALUES (?,?,?)",
                     [(batch_no, int(r["cand_id"]), i) for i, r in enumerate(rows)])
    conn.commit()
    return Batch(batch_no, w.window_id, kind, len(rows), route, False)


def member_ids(conn: sqlite3.Connection, batch_no: int) -> List[int]:
    return [int(r[0]) for r in conn.execute("SELECT cand_id FROM backlog_members WHERE batch_no = ? ORDER BY rank",
                                            (batch_no,))]


def still_to_triage(conn: sqlite3.Connection, batch_no: int, version: str, phash: str) -> List[sqlite3.Row]:
    """The batch's members with no triage row (any prompt hash) and not failed twice under `phash`, in rank order."""
    rows = conn.execute(
        "SELECT c.*, s.score, s.above_bar FROM backlog_members m JOIN candidates c USING (cand_id) "
        "LEFT JOIN scores s ON s.cand_id = c.cand_id AND s.model_version = ? WHERE m.batch_no = ? "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= ?) ORDER BY m.rank", (version, batch_no, phash, FAILS_TO_GIVE_UP)).fetchall()
    return list(rows)


def verdict_counts(conn: sqlite3.Connection, cand_ids: Sequence[int], phash: str) -> Tuple[int, int, int, int]:
    """(read, adjacent, not, not judged) of these candidates by their newest verdict under any prompt hash (a
    verdict stands once given; `phash` is kept for the callers' symmetry). Read is `read`, or `close` from the
    skill before 0.3.0; an old `adjacent` counts as not, so the second number is always 0."""
    got = {int(r[0]): r[1] for r in conn.execute(
        f"SELECT cand_id, verdict FROM triage t WHERE cand_id IN ({','.join('?' * len(cand_ids))}) "
        "AND time = (SELECT MAX(t2.time) FROM triage t2 WHERE t2.cand_id = t.cand_id)",
        tuple(cand_ids))} if cand_ids else {}
    read = sum(1 for v in got.values() if v in READ_LIKE)
    return read, 0, len(got) - read, len(cand_ids) - len(got)


def finish_batch(conn: sqlite3.Connection, b: Batch, phash: str, usd: float, now: datetime,
                 share: Optional[float], upper: Optional[float]) -> Tuple[int, int, int, int]:
    counts = verdict_counts(conn, member_ids(conn, b.batch_no), phash)
    conn.execute("UPDATE backlog_batches SET close = ?, adjacent = ?, not_ = ?, failed = ?, share = ?, wilson_upper = ?, "
                 "usd = usd + ?, done_at = ? WHERE batch_no = ?", (*counts, share, upper, usd, now.isoformat(),
                                                                   b.batch_no))
    conn.commit()
    return counts


def add_spend(conn: sqlite3.Connection, batch_no: int, usd: float) -> None:
    conn.execute("UPDATE backlog_batches SET usd = usd + ? WHERE batch_no = ?", (usd, batch_no))
    conn.commit()


def ranked_history(conn: sqlite3.Connection, w: Window) -> List[Tuple[int, int]]:
    """(close + adjacent, judged) per finished ranked batch of the window, in order."""
    rows = conn.execute("SELECT close, adjacent, not_ FROM backlog_batches WHERE window_id = ? AND kind = ? "
                        "AND done_at IS NOT NULL ORDER BY batch_no", (w.window_id, RANKED)).fetchall()
    return [(int(r[0]) + int(r[1]), int(r[0]) + int(r[1]) + int(r[2])) for r in rows]


def spend(conn: sqlite3.Connection, source: str) -> float:
    """Batch API spend over every window of this source."""
    if not _has_source(conn):
        return sum(float(r["usd"] or 0) for r in batches(conn)) if source == ALERTS else 0.0
    row = conn.execute("SELECT SUM(b.usd) FROM backlog_batches b JOIN backlog_windows w USING (window_id) "
                       "WHERE w.source = ?", (source,)).fetchone()
    return float(row[0] or 0)


def batches(conn: sqlite3.Connection, window_id: Optional[int] = None) -> List[sqlite3.Row]:
    if window_id is None:
        return conn.execute("SELECT * FROM backlog_batches ORDER BY batch_no").fetchall()
    return conn.execute("SELECT * FROM backlog_batches WHERE window_id = ? ORDER BY batch_no", (window_id,)).fetchall()


def state(conn: sqlite3.Connection, key: str) -> Any:
    row = conn.execute("SELECT value FROM backlog_state WHERE key = ?", (key,)).fetchone()
    return json.loads(row[0]) if row else None


def set_state(conn: sqlite3.Connection, key: str, value: Any) -> None:
    conn.execute("INSERT OR REPLACE INTO backlog_state (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    conn.commit()


__all__ = ["ALERTS", "BACKFILL", "CHECK", "CHECKING", "DONE", "OPEN", "RANKED", "STOPPED", "Batch", "Window",
           "WindowError", "batches", "could_not_score", "could_not_score_ids", "find_window", "finish_batch",
           "in_play", "mark_unscored", "member_ids", "members", "members_above_share", "new_batch", "normalize", "open_batch",
           "open_window", "queue", "ranked_history", "ranked_version", "ranking", "save_window", "spend", "stop_share",
           "still_to_triage", "unscored_marks",
           "unscored_split", "verdict_counts", "waiting_rerank", "windows"]
