"""`data/checks.sqlite`: row and paper check results.

Derived and droppable: rebuilt by `zotwise check`; its own version in `meta`. A paper's rows are replaced
whole when it is checked again, which happens only when its newest extraction (`extracted_at`) or its PDF
(`sha256_read`) changed. Readers (the corpus build, the renderer) open it read-only and treat a missing file
as "nothing checked".
"""

import sqlite3
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple

CHECKS_VERSION = 2       # raised when the column and symbol readings changed outcomes
SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS row_checks (
    item_key TEXT,
    field TEXT,                   -- results (quantitative_results) or parameters (key_parameters)
    position INTEGER,             -- 1-based, as in the corpus tables
    outcome TEXT,                 -- found, number_mismatch, not_found, not_verifiable, no_page, page_out_of_range
    score REAL,                   -- the quote score; NULL for a number check
    pages_searched TEXT,          -- "6,7"
    checked_at TEXT,
    sha256_read TEXT,
    extracted_at TEXT,
    PRIMARY KEY (item_key, field, position)
);
CREATE TABLE IF NOT EXISTS paper_checks (
    item_key TEXT PRIMARY KEY,
    attachment_outcome TEXT,      -- doi_found, title_found, title_not_found, unreadable
    score REAL,                   -- the title score
    duplicate_of TEXT,            -- comma-separated keys sharing bib.doi or source.pdf_sha256
    checked_at TEXT,
    sha256_read TEXT,
    extracted_at TEXT
);
"""
RowKey = Tuple[str, str, int]
RowValue = Tuple[str, Optional[float], str]


def connect(path: Path) -> sqlite3.Connection:
    """Open for writing; a database at another version is dropped and recreated (it is derived)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    if row is not None and row["value"] != str(CHECKS_VERSION):
        conn.executescript("DROP TABLE row_checks; DROP TABLE paper_checks; DELETE FROM meta;")
        conn.executescript(SCHEMA)
    conn.execute("INSERT INTO meta (key, value) VALUES ('version', ?) ON CONFLICT(key) DO UPDATE SET "
                 "value=excluded.value", (str(CHECKS_VERSION),))
    conn.commit()
    return conn


def open_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """None when there is no database, or it is at another version: nothing counts as checked."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute("SELECT value FROM meta WHERE key = 'version'").fetchone()
    except sqlite3.DatabaseError:
        conn.close()
        return None
    if row is None or row["value"] != str(CHECKS_VERSION):
        conn.close()
        return None
    return conn


def checked(conn: sqlite3.Connection) -> Dict[str, Tuple[Optional[str], Optional[str]]]:
    """Item key -> (sha256_read, extracted_at) it was last checked at."""
    return {r["item_key"]: (r["sha256_read"], r["extracted_at"])
            for r in conn.execute("SELECT item_key, sha256_read, extracted_at FROM paper_checks")}


def write_paper(conn: sqlite3.Connection, key: str, rows: Iterable[Tuple[str, int, str, Optional[float], str]],
                attachment: Optional[str], score: Optional[float], checked_at: str, sha256_read: Optional[str],
                extracted_at: Optional[str]) -> None:
    """Replace one paper's results. `rows`: (field, position, outcome, score, pages_searched)."""
    conn.execute("DELETE FROM row_checks WHERE item_key = ?", (key,))
    conn.executemany("INSERT INTO row_checks VALUES (?,?,?,?,?,?,?,?,?)",
                     [(key, f, pos, out, sc, pages, checked_at, sha256_read, extracted_at)
                      for f, pos, out, sc, pages in rows])
    conn.execute("""INSERT INTO paper_checks (item_key, attachment_outcome, score, duplicate_of, checked_at,
                        sha256_read, extracted_at) VALUES (?,?,?,NULL,?,?,?)
                    ON CONFLICT(item_key) DO UPDATE SET attachment_outcome=excluded.attachment_outcome,
                        score=excluded.score, checked_at=excluded.checked_at, sha256_read=excluded.sha256_read,
                        extracted_at=excluded.extracted_at""",
                 (key, attachment, score, checked_at, sha256_read, extracted_at))


def write_duplicates(conn: sqlite3.Connection, dups: Dict[str, List[str]]) -> None:
    """Recomputed over every paper each run: a duplicate depends on other papers, not on this one alone."""
    conn.execute("UPDATE paper_checks SET duplicate_of = NULL")
    conn.executemany("UPDATE paper_checks SET duplicate_of = ? WHERE item_key = ?",
                     [(",".join(others), key) for key, others in dups.items()])


def row_outcomes(conn: Optional[sqlite3.Connection]) -> Dict[RowKey, RowValue]:
    """(item key, field, position) -> (outcome, score, pages searched); empty when nothing is checked."""
    if conn is None:
        return {}
    return {(r["item_key"], r["field"], r["position"]): (r["outcome"], r["score"], r["pages_searched"])
            for r in conn.execute("SELECT * FROM row_checks")}


def paper_rows(conn: Optional[sqlite3.Connection]) -> Dict[str, sqlite3.Row]:
    if conn is None:
        return {}
    return {r["item_key"]: r for r in conn.execute("SELECT * FROM paper_checks")}


def read_outcomes(path: Path) -> Dict[RowKey, RowValue]:
    """row_outcomes from the file at path, opened read-only; empty when there is none."""
    conn = open_readonly(path)
    try:
        return row_outcomes(conn)
    finally:
        if conn is not None:
            conn.close()


def is_due(done: Dict[str, Tuple[Optional[str], Optional[str]]], key: str, sha256_read: Optional[str],
           extracted_at: Optional[str]) -> bool:
    """A paper is checked again only when its newest extraction or its PDF changed."""
    return done.get(key) != (sha256_read, extracted_at)


def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))


# What the corpus build and the renderer read: per paper, the outcomes of its current extraction only. A row
# checked against an earlier extraction (a re-extraction not checked yet) is not shown: its positions may
# name other rows now.
PaperOutcomes = Dict[Tuple[str, int], str]


def current_outcomes(path: Path) -> Dict[str, Tuple[Optional[str], PaperOutcomes]]:
    """Item key -> (extracted_at checked, (field, position) -> outcome); empty when nothing is checked."""
    conn = open_readonly(path)
    if conn is None:
        return {}
    try:
        out: Dict[str, Tuple[Optional[str], PaperOutcomes]] = {}
        for r in conn.execute("SELECT item_key, extracted_at FROM paper_checks"):
            out[r["item_key"]] = (r["extracted_at"], {})
        for r in conn.execute("SELECT item_key, field, position, outcome, extracted_at FROM row_checks"):
            entry = out.get(r["item_key"])
            if entry is not None and entry[0] == r["extracted_at"]:
                entry[1][(r["field"], r["position"])] = r["outcome"]
        return out
    finally:
        conn.close()


def for_extraction(outcomes: Dict[str, Tuple[Optional[str], PaperOutcomes]], key: str,
                   extracted_at: Optional[str]) -> Optional[PaperOutcomes]:
    """The paper's outcomes when they were checked on this extraction; None when unchecked or stale."""
    entry = outcomes.get(key)
    return entry[1] if entry is not None and entry[0] == extracted_at else None


def render_digest(path: Path) -> Optional[str]:
    """A hash of what a render reads from the store, for the render fingerprint; None with no store."""
    import hashlib
    import json
    outcomes = current_outcomes(path)
    if not outcomes:
        return None
    flat = sorted([k, at, sorted([f, p, o] for (f, p), o in rows.items())] for k, (at, rows) in outcomes.items())
    return hashlib.sha256(json.dumps(flat).encode()).hexdigest()
