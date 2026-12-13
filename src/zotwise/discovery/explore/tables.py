"""The explore command's tables in the discovery store, created on first use (no schema step: nothing older reads
them).

- `explore_runs`: one row per named run: its target (a collection or the recent days), the options it was
  started with, its fetch run id (a `runs` row of kind `explore`, whose sightings carry the papers' features), its
  note and its counts.
- `explore_seeds`: the run's seeds, skipped ones included with the reason: DOI, title, collections, whether it is
  a Reference paper or a classic (more citers in the window than `explore_classics_line`), the citers OpenAlex
  counted, and what the fetch pulled.
- `explore_papers`: which papers each seed brought to the run and by which source (`citers` or `similar`). A paper
  a rule left out keeps its row, marked with the rule in `dropped`: nothing is deleted.
- `explore_asked`: per seed and source, the day the last fetch reached, so a later run over the same seed pulls
  only what is newer.
"""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

TABLES = """
CREATE TABLE IF NOT EXISTS explore_runs (
    name TEXT PRIMARY KEY,
    target TEXT,                  -- "collection:<name>" or "recent:<days>"
    created_at TEXT,
    years INTEGER,
    options TEXT,                 -- JSON: all_citers, no_citers, top
    run_id TEXT,                  -- the fetch's runs row (kind explore); NULL before the fetch
    note_file TEXT,               -- vault-relative
    counts TEXT                   -- JSON
);
CREATE TABLE IF NOT EXISTS explore_seeds (
    name TEXT,
    doi TEXT,
    title TEXT,
    item_key TEXT,
    collections TEXT,             -- JSON list of collection names
    reference INTEGER,            -- 1: a Reference paper (its collection was named on purpose)
    classic INTEGER,              -- 1: more citers in the window than the classics line
    citers INTEGER,               -- OpenAlex's count of citers in the window; NULL when not asked
    skipped TEXT,                 -- why it does not seed this run; NULL for a seed
    pulled INTEGER DEFAULT 0,     -- papers the fetch brought from it
    PRIMARY KEY (name, doi)
);
CREATE TABLE IF NOT EXISTS explore_papers (
    name TEXT,
    cand_id INTEGER,
    seed_doi TEXT,
    source TEXT,                  -- citers or similar
    dropped TEXT,                 -- the rule that left it out; NULL when kept
    PRIMARY KEY (name, cand_id, seed_doi, source)
);
CREATE INDEX IF NOT EXISTS explore_papers_cand ON explore_papers (cand_id);
CREATE TABLE IF NOT EXISTS explore_asked (
    seed_doi TEXT,
    source TEXT,
    through TEXT,                 -- YYYY-MM-DD the last fetch reached
    PRIMARY KEY (seed_doi, source)
);
"""

CITERS, SIMILAR = "citers", "similar"
SOURCES = (CITERS, SIMILAR)
EXPLORE_KIND = "explore"         # the runs.kind of an explore fetch


def ensure(conn: sqlite3.Connection) -> None:
    conn.executescript(TABLES)


def has_tables(conn: sqlite3.Connection) -> bool:
    """Whether the store has the explore tables (a read-only open never creates them)."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'explore_runs'").fetchone() \
        is not None


@dataclass(frozen=True)
class ExploreRun:
    name: str
    target: str
    created_at: str
    years: int
    options: Dict[str, Any]
    run_id: Optional[str]
    note_file: Optional[str]
    counts: Dict[str, Any]

    @property
    def target_words(self) -> str:
        kind, _, value = self.target.partition(":")
        if kind == "lookback":
            return f"the weekly run's old two-year look-back ({value})"
        return f"collection {value}" if kind == "collection" else f"library additions of the last {value} days"


def _run(row: sqlite3.Row) -> ExploreRun:
    return ExploreRun(row["name"], row["target"], row["created_at"], int(row["years"] or 0),
                      json.loads(row["options"] or "{}"), row["run_id"], row["note_file"],
                      json.loads(row["counts"] or "{}"))


def get_run(conn: sqlite3.Connection, name: str) -> Optional[ExploreRun]:
    if not has_tables(conn):
        return None
    row = conn.execute("SELECT * FROM explore_runs WHERE name = ?", (name,)).fetchone()
    return None if row is None else _run(row)


def all_runs(conn: sqlite3.Connection) -> List[ExploreRun]:
    if not has_tables(conn):
        return []
    return [_run(r) for r in conn.execute("SELECT * FROM explore_runs ORDER BY created_at, name")]


def save_run(conn: sqlite3.Connection, run: ExploreRun) -> None:
    conn.execute("INSERT OR REPLACE INTO explore_runs (name, target, created_at, years, options, run_id, note_file, "
                 "counts) VALUES (?,?,?,?,?,?,?,?)",
                 (run.name, run.target, run.created_at, run.years, json.dumps(run.options, sort_keys=True),
                  run.run_id, run.note_file, json.dumps(run.counts, sort_keys=True)))


def kept_ids(conn: sqlite3.Connection, name: str) -> List[int]:
    """The run's papers no rule left out, each once."""
    return [int(r[0]) for r in conn.execute(
        "SELECT DISTINCT cand_id FROM explore_papers p WHERE name = ? AND dropped IS NULL "
        "ORDER BY cand_id", (name,))]


def asked_through(conn: sqlite3.Connection, seed_doi: str, source: str) -> Optional[str]:
    row = conn.execute("SELECT through FROM explore_asked WHERE seed_doi = ? AND source = ?",
                       (seed_doi, source)).fetchone()
    return None if row is None else str(row[0])


def mark_asked(conn: sqlite3.Connection, seed_doi: str, source: str, through: str) -> None:
    conn.execute("INSERT OR REPLACE INTO explore_asked (seed_doi, source, through) VALUES (?,?,?)",
                 (seed_doi, source, through))


__all__ = ["CITERS", "EXPLORE_KIND", "ExploreRun", "SIMILAR", "SOURCES", "all_runs", "asked_through", "ensure",
           "get_run", "has_tables", "kept_ids", "mark_asked", "save_run"]
