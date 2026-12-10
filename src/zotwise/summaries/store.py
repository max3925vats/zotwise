"""<data_dir>/summaries.sqlite: one current row per concept key and part.

A part is `summary` (the library summary) or `explainer` (the background explainer).
Writing a part supersedes the current row for that key and part: the old row gets `superseded_at` and is
kept, never deleted. Untracked, like concepts_merges.yaml.
"""

import hashlib
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

SUMMARY, EXPLAINER = "summary", "explainer"
PARTS = (SUMMARY, EXPLAINER)
LONG, SHORT, NOT_GENERAL = "long", "short", "not_general"
EXPLAINER_KINDS = (LONG, SHORT, NOT_GENERAL)

DDL = """
CREATE TABLE IF NOT EXISTS texts (
    id INTEGER PRIMARY KEY,
    concept_key TEXT NOT NULL,
    part TEXT NOT NULL,              -- summary or explainer
    canonical TEXT,                  -- the concept's name when written, for reading the store by eye
    in_library TEXT, roles TEXT,     -- roles: JSON list of bullets
    development TEXT, agreements TEXT,
    cited TEXT,                      -- JSON list of item keys
    cited_at TEXT,                   -- JSON {item key: its extracted_at when written}
    explainer TEXT, explainer_kind TEXT,
    papers TEXT NOT NULL,            -- JSON list of the item keys it was written from, sorted
    run_id TEXT, model TEXT, effort TEXT, skill_hash TEXT,
    written_at TEXT NOT NULL,
    superseded_at TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS texts_current ON texts (concept_key, part) WHERE superseded_at IS NULL;
-- Refused on a model: a concept whose batch was refused on a model is skipped
-- by plain runs on that model until a stored ok result clears it. Created in place on an older store.
CREATE TABLE IF NOT EXISTS refused (
    concept_key TEXT NOT NULL,
    model TEXT NOT NULL,
    canonical TEXT,                  -- the concept's name when marked, for reading the store by eye
    run_id TEXT,
    marked_at TEXT NOT NULL,
    PRIMARY KEY (concept_key, model)
);
"""
_COLS = ("concept_key", "part", "canonical", "in_library", "roles", "development", "agreements", "cited",
         "cited_at", "explainer", "explainer_kind", "papers", "run_id", "model", "effort", "skill_hash", "written_at")


@dataclass(frozen=True)
class Stored:
    """One current row."""

    concept_key: str
    part: str
    papers: Tuple[str, ...]
    written_at: str
    canonical: str = ""
    in_library: str = ""
    roles: Tuple[str, ...] = ()
    development: str = ""
    agreements: str = ""
    cited: Tuple[str, ...] = ()
    # Each cited paper's extracted_at when the summary was written; empty for rows from
    # before the column, which are compared with written_at instead.
    cited_at: Tuple[Tuple[str, str], ...] = ()
    explainer: str = ""
    explainer_kind: str = ""
    run_id: str = ""
    model: str = ""
    effort: str = ""
    skill_hash: str = ""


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
    """Every current row, by concept key then part."""

    rows: Dict[str, Dict[str, Stored]] = field(default_factory=dict)

    def get(self, key: str, part: str) -> Optional[Stored]:
        return self.rows.get(key, {}).get(part)

    def keys(self) -> List[str]:
        return sorted(self.rows)

    def written_from(self) -> Dict[str, Tuple[str, ...]]:
        """Stored key -> the papers its text was written from (the summary's, else the explainer's)."""
        return {k: (parts.get(SUMMARY) or parts[EXPLAINER]).papers for k, parts in self.rows.items()}


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread off: a run holds this connection while session workers read its data_version.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.executescript(DDL)
    # A store from before cited_at gains the column in place; its rows keep NULL (compared by written_at).
    if "cited_at" not in {r[1] for r in conn.execute("PRAGMA table_info(texts)")}:
        conn.execute("ALTER TABLE texts ADD COLUMN cited_at TEXT")
        conn.commit()
    return conn


def _row(r: sqlite3.Row) -> Stored:
    return Stored(concept_key=r["concept_key"], part=r["part"], papers=tuple(json.loads(r["papers"])),
                  written_at=r["written_at"], canonical=r["canonical"] or "", in_library=r["in_library"] or "",
                  roles=tuple(json.loads(r["roles"] or "[]")), development=r["development"] or "",
                  agreements=r["agreements"] or "", cited=tuple(json.loads(r["cited"] or "[]")),
                  cited_at=tuple(sorted(json.loads(r["cited_at"]).items()))
                  if "cited_at" in r.keys() and r["cited_at"] else (),
                  explainer=r["explainer"] or "", explainer_kind=r["explainer_kind"] or "",
                  run_id=r["run_id"] or "", model=r["model"] or "", effort=r["effort"] or "",
                  skill_hash=r["skill_hash"] or "")


READ_TIMEOUT = 60.0     # seconds a reader waits for a writer's lock on the store


def read_current(path: Path) -> Current:
    """Every current row; an absent store has none. Opened read-only, so a render never creates it."""
    current = Current()
    if not path.exists():
        return current
    # Triage reads this under the discovery lock while a summaries run may write it; wait out a write.
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=READ_TIMEOUT)
    conn.row_factory = sqlite3.Row
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'texts'").fetchone() is None:
            return current
        for r in conn.execute("SELECT * FROM texts WHERE superseded_at IS NULL ORDER BY concept_key, part"):
            current.rows.setdefault(r["concept_key"], {})[r["part"]] = _row(r)
    finally:
        conn.close()
    return current


def store_digest(path: Path) -> Optional[str]:
    """What the render reads from the store, as one hash (the render fingerprint covers the store).
    None while there is no store, so a library without one keeps the fingerprint it had."""
    if not path.exists():
        return None
    digest = hashlib.sha256()
    current = read_current(path)
    for key in current.keys():
        for part, s in sorted(current.rows[key].items()):
            digest.update(json.dumps([key, part, s.in_library, list(s.roles), s.development, s.agreements,
                                      s.explainer, s.explainer_kind, list(s.papers), s.written_at],
                                     ensure_ascii=False).encode())
    return digest.hexdigest()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def write_part(conn: sqlite3.Connection, key: str, part: str, canonical: str, papers: Iterable[str],
               values: Dict[str, Any], prov: Provenance, when: Optional[str] = None) -> None:
    """Supersede the current row for (key, part), if any, and insert the new one. The caller commits."""
    when = when or now_iso()
    conn.execute("UPDATE texts SET superseded_at = ? WHERE concept_key = ? AND part = ? AND superseded_at IS NULL",
                 (when, key, part))
    row = {"concept_key": key, "part": part, "canonical": canonical,
           "in_library": values.get("in_library"), "roles": json.dumps(list(values.get("roles") or [])),
           "development": values.get("development"), "agreements": values.get("agreements"),
           "cited": json.dumps(list(values.get("cited") or [])),
           "cited_at": json.dumps(dict(sorted((values.get("cited_at") or {}).items()))) if values.get("cited_at")
           else None,
           "explainer": values.get("explainer"), "explainer_kind": values.get("explainer_kind"),
           "papers": json.dumps(sorted(papers)), "run_id": prov.run_id, "model": prov.model,
           "effort": prov.effort, "skill_hash": prov.skill_hash, "written_at": when}
    conn.execute(f"INSERT INTO texts ({', '.join(_COLS)}) VALUES ({', '.join('?' * len(_COLS))})",
                 [row[c] for c in _COLS])
    if prov.route is not None:
        mark_route(conn, "texts", prov.route)


def rekey(conn: sqlite3.Connection, moves: Dict[str, str], names: Dict[str, str]) -> None:
    """Renamed only: every row of the concept, superseded ones too, follows it to the key it now
    has, so its history stays under one key; the current rows take its current name. The caller commits."""
    for old, new in moves.items():
        conn.execute("UPDATE texts SET concept_key = ? WHERE concept_key = ?", (new, old))
        conn.execute("UPDATE texts SET canonical = ? WHERE concept_key = ? AND superseded_at IS NULL",
                     (names.get(new, ""), new))
        # A refused mark follows too; one the new key already has on the same model wins.
        conn.execute("UPDATE OR IGNORE refused SET concept_key = ?, canonical = ? WHERE concept_key = ?",
                     (new, names.get(new, ""), old))
        conn.execute("DELETE FROM refused WHERE concept_key = ?", (old,))


@dataclass(frozen=True)
class Refused:
    """One concept marked refused on one model."""

    concept_key: str
    model: str
    canonical: str
    run_id: str
    marked_at: str


def read_refused(path: Path) -> List[Refused]:
    """Every refused mark, by concept key then model; an absent store, or one from before the marks, has none.
    Opened read-only, like read_current."""
    if not path.exists():
        return []
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'refused'").fetchone() is None:
            return []
        return [Refused(k, m, c or "", r or "", w) for k, m, c, r, w in conn.execute(
            "SELECT concept_key, model, canonical, run_id, marked_at FROM refused ORDER BY concept_key, model")]
    finally:
        conn.close()


def mark_refused(conn: sqlite3.Connection, names: Dict[str, str], model: str, run_id: str,
                 when: Optional[str] = None) -> None:
    """Mark these concepts (key -> canonical) refused on `model`; a mark already there is renewed. The caller
    commits."""
    when = when or now_iso()
    conn.executemany("INSERT OR REPLACE INTO refused (concept_key, model, canonical, run_id, marked_at) "
                     "VALUES (?, ?, ?, ?, ?)", [(k, model, c, run_id, when) for k, c in names.items()])


def clear_refused(conn: sqlite3.Connection, keys: Iterable[str]) -> None:
    """A stored ok result clears the concept's marks, on every model. The caller commits."""
    conn.executemany("DELETE FROM refused WHERE concept_key = ?", [(k,) for k in keys])


def oldest_summary(current: Current) -> Optional[Stored]:
    rows = [r for parts in current.rows.values() for p, r in parts.items() if p == SUMMARY]
    return min(rows, key=lambda r: r.written_at) if rows else None


def mark_route(conn: sqlite3.Connection, table: str, route: str) -> None:
    """The route of the row just inserted, in a `route` column added the first time one is written."""
    if "route" not in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN route TEXT")
    conn.execute(f"UPDATE {table} SET route = ? WHERE rowid = last_insert_rowid()", (route,))
