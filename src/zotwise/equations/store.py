"""<data_dir>/equation_fills.sqlite: one current row per (item_key, position).

A row is the answer for one null equation of one extraction (`extracted_at` of the JSON it came from): any
status, not only `transcribed`. Writing a row supersedes the current one for that equation: the old row gets
`superseded_at` and is kept, never deleted. Refused marks are per equation, extraction and model.
Positions are 1-based, as in the corpus database's `equations` table. Untracked, like summaries.sqlite.
"""

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

TRANSCRIBED, AMBIGUOUS, NOT_ON_PAGE, UNREADABLE = "transcribed", "ambiguous", "not_on_page", "unreadable"
STATUSES = (TRANSCRIBED, AMBIGUOUS, NOT_ON_PAGE, UNREADABLE)
HIGH, MEDIUM, LOW = "high", "medium", "low"
CONFIDENCES = (HIGH, MEDIUM, LOW)
DPI = 150

DDL = """
CREATE TABLE IF NOT EXISTS fills (
    id INTEGER PRIMARY KEY,
    item_key TEXT NOT NULL,
    position INTEGER NOT NULL,       -- 1-based index in key_equations
    label TEXT,                      -- the corpus display label, for reading the store by eye
    extracted_at TEXT NOT NULL,      -- the source JSON's source.extracted_at
    page INTEGER, dpi INTEGER,
    status TEXT NOT NULL,
    expression TEXT, confidence TEXT,
    unlisted_symbols TEXT,           -- JSON list
    note TEXT,
    model TEXT, effort TEXT, skill_hash TEXT, run_id TEXT,
    written_at TEXT NOT NULL,
    superseded_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS fills_current ON fills (item_key, position) WHERE superseded_at IS NULL;
CREATE TABLE IF NOT EXISTS refused (
    item_key TEXT NOT NULL,
    position INTEGER NOT NULL,
    extracted_at TEXT NOT NULL,
    model TEXT NOT NULL,
    label TEXT,
    run_id TEXT,
    marked_at TEXT NOT NULL,
    PRIMARY KEY (item_key, position, extracted_at, model)
);
"""
_COLS = ("item_key", "position", "label", "extracted_at", "page", "dpi", "status", "expression", "confidence",
         "unlisted_symbols", "note", "model", "effort", "skill_hash", "run_id", "written_at")

EqId = Tuple[str, int]


@dataclass(frozen=True)
class Fill:
    """One current row."""

    item_key: str
    position: int
    extracted_at: str
    status: str
    written_at: str
    label: str = ""
    page: Optional[int] = None
    dpi: Optional[int] = None
    expression: Optional[str] = None
    confidence: Optional[str] = None
    unlisted_symbols: Tuple[str, ...] = ()
    note: Optional[str] = None
    model: str = ""
    effort: str = ""
    skill_hash: str = ""
    run_id: str = ""


@dataclass(frozen=True)
class Provenance:
    run_id: str
    model: str
    effort: str
    skill_hash: str
    # "batch_api" for a row the Batch API route wrote; None (no column written)
    # on the subscription route, so those rows and stores are as before.
    route: Optional[str] = None


@dataclass
class Current:
    """Every current row, by (item_key, position)."""

    rows: Dict[EqId, Fill] = field(default_factory=dict)

    def matching(self, item_key: str, position: int, extracted_at: str) -> Optional[Fill]:
        """The current row for this equation only when it answers this extraction (a
        re-extraction makes earlier rows stale)."""
        row = self.rows.get((item_key, position))
        return row if row is not None and row.extracted_at == extracted_at else None

    def for_item(self, item_key: str, extracted_at: str) -> Dict[int, Fill]:
        """position -> transcribed row of this extraction: what the render and the corpus database use."""
        return {pos: f for (key, pos), f in self.rows.items()
                if key == item_key and f.extracted_at == extracted_at and f.status == TRANSCRIBED}


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread off: a run holds this connection while session workers read its data_version.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.executescript(DDL)
    return conn


def _row(r: sqlite3.Row) -> Fill:
    return Fill(item_key=r["item_key"], position=int(r["position"]), extracted_at=r["extracted_at"],
                status=r["status"], written_at=r["written_at"], label=r["label"] or "", page=r["page"],
                dpi=r["dpi"], expression=r["expression"], confidence=r["confidence"],
                unlisted_symbols=tuple(json.loads(r["unlisted_symbols"] or "[]")), note=r["note"],
                model=r["model"] or "", effort=r["effort"] or "", skill_hash=r["skill_hash"] or "",
                run_id=r["run_id"] or "")


def read_current(path: Path) -> Current:
    """Every current row; an absent store has none. Opened read-only, so a render never creates it."""
    current = Current()
    if not path.exists():
        return current
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'fills'").fetchone() is None:
            return current
        for r in conn.execute("SELECT * FROM fills WHERE superseded_at IS NULL ORDER BY item_key, position"):
            current.rows[(r["item_key"], int(r["position"]))] = _row(r)
    finally:
        conn.close()
    return current


def store_digest(path: Path) -> Optional[str]:
    """What the render reads from the store, as one hash (the render fingerprint covers the store).
    None while there is no store, so a library without one keeps the fingerprint it had."""
    if not path.exists():
        return None
    digest = hashlib.sha256()
    for (key, pos), f in sorted(read_current(path).rows.items()):
        digest.update(json.dumps([key, pos, f.extracted_at, f.status, f.expression, f.confidence,
                                  list(f.unlisted_symbols), f.note, f.page, f.written_at],
                                 ensure_ascii=False).encode())
    return digest.hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_fill(conn: sqlite3.Connection, fill: Fill, prov: Provenance, when: Optional[str] = None) -> None:
    """Supersede the current row for the equation, if any, and insert this one. The caller commits."""
    when = when or now_iso()
    conn.execute("UPDATE fills SET superseded_at = ? WHERE item_key = ? AND position = ? AND superseded_at IS NULL",
                 (when, fill.item_key, fill.position))
    row = {"item_key": fill.item_key, "position": fill.position, "label": fill.label,
           "extracted_at": fill.extracted_at, "page": fill.page, "dpi": fill.dpi, "status": fill.status,
           "expression": fill.expression, "confidence": fill.confidence,
           "unlisted_symbols": json.dumps(list(fill.unlisted_symbols), ensure_ascii=False), "note": fill.note,
           "model": prov.model, "effort": prov.effort, "skill_hash": prov.skill_hash, "run_id": prov.run_id,
           "written_at": when}
    conn.execute(f"INSERT INTO fills ({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))})",
                 [row[c] for c in _COLS])
    if prov.route is not None:
        mark_route(conn, "fills", prov.route)


@dataclass(frozen=True)
class Refused:
    """One equation of one extraction marked refused on one model."""

    item_key: str
    position: int
    extracted_at: str
    model: str
    label: str
    run_id: str
    marked_at: str


def read_refused(path: Path) -> List[Refused]:
    """Every refused mark; an absent store has none. Opened read-only, like read_current."""
    if not path.exists():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'refused'").fetchone() is None:
            return []
        return [Refused(k, int(p), e, m, lab or "", r or "", w) for k, p, e, m, lab, r, w in conn.execute(
            "SELECT item_key, position, extracted_at, model, label, run_id, marked_at FROM refused "
            "ORDER BY item_key, position, model")]
    finally:
        conn.close()


def mark_refused(conn: sqlite3.Connection, eqs: Iterable[Tuple[str, int, str, str]], model: str, run_id: str,
                 when: Optional[str] = None) -> None:
    """Mark these equations (item_key, position, extracted_at, label) refused on `model`; a mark already
    there is renewed. The caller commits."""
    when = when or now_iso()
    conn.executemany("INSERT OR REPLACE INTO refused (item_key, position, extracted_at, model, label, run_id, "
                     "marked_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     [(k, p, e, model, lab, run_id, when) for k, p, e, lab in eqs])


def clear_refused(conn: sqlite3.Connection, ids: Iterable[EqId]) -> None:
    """A stored answer clears the equation's marks, on every model, as for summaries. The caller
    commits."""
    conn.executemany("DELETE FROM refused WHERE item_key = ? AND position = ?", list(ids))


def mark_route(conn: sqlite3.Connection, table: str, route: str) -> None:
    """The route of the row just inserted, in a `route` column added the first time one is written."""
    if "route" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN route TEXT")
    conn.execute(f"UPDATE {table} SET route = ? WHERE rowid = last_insert_rowid()", (route,))
