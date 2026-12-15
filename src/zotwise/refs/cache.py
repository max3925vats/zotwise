"""The two reference caches under <data_dir>/refs/: OpenAlex reference lists and Crossref lookups.

Untracked and rebuildable, but a rebuild costs thousands of network calls, so nothing here
ever deletes rows. Times are UTC ISO strings, compared after parsing.
"""

import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Optional

OPENALEX_NAME = "openalex_cache.sqlite"
CROSSREF_NAME = "crossref_cache.sqlite"

OPENALEX_SCHEMA = """
CREATE TABLE IF NOT EXISTS works (
    item_key TEXT PRIMARY KEY,
    doi TEXT,                     -- the Zotero DOI it was fetched by, lowercased
    work_id TEXT,                 -- OpenAlex short id (W...); NULL when OpenAlex does not know the DOI
    referenced_works TEXT,        -- JSON list of short ids
    has_list INTEGER,             -- 1 when OpenAlex returned a non-empty reference list
    is_retracted INTEGER,         -- OpenAlex's flag, 1 or 0; NULL when unknown (no work, or fetched before the flag)
    zotero_version INTEGER,
    fetched_at TEXT
);
"""
CROSSREF_SCHEMA = """
CREATE TABLE IF NOT EXISTS strings (
    ref_hash TEXT PRIMARY KEY,    -- sha256 of the verbatim reference string
    reference_string TEXT,
    status TEXT,                  -- matched or unmatched
    doi TEXT,                     -- the accepted DOI; NULL when unmatched
    rule TEXT,                    -- printed_doi or bibliographic: the path taken
    score REAL,                   -- Crossref's relevance score (search hits only)
    reason TEXT,                  -- the first failed check, or no_hit, printed_doi_not_in_crossref
    checks TEXT,                  -- JSON: each checked field, its values and verdict
    cr_doi TEXT, cr_title TEXT, cr_family TEXT, cr_year INTEGER, cr_volume TEXT, cr_page TEXT,
    cr_article TEXT,              -- Crossref article number (journals that number articles, not pages)
    rule_version INTEGER,         -- match.RULE_VERSION the verdict was made under; NULL means 1
    cr_type TEXT,                 -- Crossref record type (journal-article, posted-content, ...)
    cr_update INTEGER,            -- 1 when the record is an update notice (it carries update-to)
    queried_at TEXT
);
CREATE TABLE IF NOT EXISTS failed (
    ref_hash TEXT PRIMARY KEY,    -- a string whose last lookup failed for a reason other than an outage
    failed_at TEXT,
    reason TEXT                   -- retried on the next run, after every other string
);
"""
# Columns added after a cache was first created: added in place, existing rows keep NULL.
CROSSREF_ADDED = {"cr_article": "TEXT", "rule_version": "INTEGER", "cr_type": "TEXT", "cr_update": "INTEGER"}
OPENALEX_ADDED = {"is_retracted": "INTEGER"}


# The columns added later, per main table: `works` in the OpenAlex cache, `strings` in the Crossref cache.
ADDED_COLUMNS = {"works": OPENALEX_ADDED, "strings": CROSSREF_ADDED}


def open_cache(path: Path, schema: str, table: str) -> sqlite3.Connection:
    """Open (creating when missing) a cache with `schema`, adding to `table`, its main table (`works` or
    `strings`), the columns that came after it was first created."""
    added = ADDED_COLUMNS[table]
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.executescript(schema)
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col, kind in added.items():
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    conn.commit()
    return conn


def open_cache_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """For render, status and dry runs: None when the cache does not exist; never creates one."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def age_days(stamp: Optional[str], now: datetime) -> float:
    if not stamp:
        return float("inf")
    return (now - datetime.fromisoformat(stamp)).total_seconds() / 86400
