"""State database <data_dir>/state.sqlite: items, extractions, failures, refusals and holds.

Not droppable: failure counts, refusals and holds, the attachment gate's holds and releases, and what each
extraction was requested with and served (the models, the hashes of the PDF it read) are recorded only here. The
items table is refreshed from each inventory. The schema is created on open; columns added since are added by
`migrate`.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from .queue import SHARED_PDF, Candidate

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    item_key TEXT PRIMARY KEY,
    zotero_version INTEGER,
    item_type TEXT,
    tags TEXT,                    -- JSON list
    date_added TEXT,
    title TEXT,
    attachment_key TEXT,
    sha256_zotero TEXT,
    mime_wrapped INTEGER,
    eligible INTEGER,
    ineligible_reason TEXT,
    shared_pdf INTEGER,
    in_zotero INTEGER,
    metadata_mismatch TEXT,       -- JSON list of mismatched metadata fields; NULL when no JSON
    sha256_read TEXT              -- hash of the bytes a session reads (state version 2)
);
CREATE TABLE IF NOT EXISTS extractions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT,
    item_key TEXT,
    skill_version TEXT,
    json_path TEXT,
    model_requested TEXT,
    effort TEXT,                  -- the effort the session was started with
    models_served TEXT,           -- JSON list
    model_mismatch INTEGER,
    sha256_zotero TEXT,
    sha256_read TEXT,
    extracted_at TEXT,
    outcome TEXT,                 -- ok, failed, model_mismatch, usage_limit, refused
    reason TEXT
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT                    -- rendered_fingerprint: render_step.corpus_fingerprint at the last good render
);
CREATE TABLE IF NOT EXISTS citations (
    citing_key TEXT,              -- rebuilt in full, never edited
    cited_key TEXT,               -- NULL: a key citation resolved to a DOI outside the library
    doi TEXT,
    in_openalex INTEGER,
    key_citation INTEGER,
    ref_markers TEXT,             -- JSON lists, one entry per key citation giving this pair
    ref_hashes TEXT,
    relations TEXT
);
CREATE TABLE IF NOT EXISTS attachment_holds (
    item_key TEXT PRIMARY KEY,    -- state version 2: the attachment gate's wrong_pdf hold
    sha256_read TEXT,             -- the PDF the hold was set on; another PDF clears it
    outcome TEXT,                 -- title_not_found
    score REAL,
    checked_at TEXT
);
CREATE TABLE IF NOT EXISTS attachment_releases (
    item_key TEXT PRIMARY KEY,    -- `zotwise ingest release`: a false wrong_pdf hold, released
    sha256_read TEXT,             -- the PDF accepted as the right one; the gate passes it, another PDF is checked
    released_at TEXT
);
CREATE TABLE IF NOT EXISTS failures (
    item_key TEXT,
    skill_version TEXT,
    count INTEGER,
    last_reason TEXT,
    held INTEGER,
    PRIMARY KEY (item_key, skill_version)
);
CREATE TABLE IF NOT EXISTS refusals (
    item_key TEXT,                -- counted apart from failures: a refusal is about one paper
    skill_version TEXT,
    model TEXT,                   -- the model requested
    count INTEGER,
    last_reason TEXT,
    held INTEGER,
    PRIMARY KEY (item_key, skill_version, model)
);
"""
# Version 2: items.sha256_read and the attachment_holds table.
STATE_VERSION = 2
HOLD_AFTER = 2   # held after the second failure
HOLD_AFTER_REFUSALS = 3   # held after the third: the safety check does not always trigger twice on a paper


def connect(path: Path) -> sqlite3.Connection:
    # check_same_thread off: session workers read data_version on the run's connection (own_writes), under
    # its lock, while only the parent writes through it.
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.executescript(SCHEMA)
    # The one additive column since the schema was first created: a database from before it gains the
    # column (NULL for its rows: the effort was then Claude Code's default, not recorded). Its rows are the
    # record of which JSONs are verified, so the table is never dropped to add it.
    if "effort" not in {r[1] for r in conn.execute("PRAGMA table_info(extractions)")}:
        conn.execute("ALTER TABLE extractions ADD COLUMN effort TEXT")
        conn.commit()
    migrate(conn)
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    """Bring a database to STATE_VERSION in place. Version 1 (no `state_version` row) gains items.sha256_read,
    NULL until the next inventory update fills it; the extraction rows are kept, as for `effort`."""
    if "sha256_read" not in {r[1] for r in conn.execute("PRAGMA table_info(items)")}:
        conn.execute("ALTER TABLE items ADD COLUMN sha256_read TEXT")
    conn.execute("INSERT INTO meta (key, value) VALUES ('state_version', ?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(STATE_VERSION),))
    conn.commit()


def has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
    """For readers that open the database read-only and may meet one from before a migration."""
    return column in {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def open_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """For a dry run and `status`: None when no database exists yet; never creates one."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def update_items(conn: sqlite3.Connection, items: List[Dict[str, Any]], decided: Dict[str, Candidate]) -> List[str]:
    """Upsert every inventory item; items no longer in the inventory get in_zotero 0.

    Returns the keys that left Zotero since the previous update.
    """
    present = {i["item_key"] for i in items}
    for item in items:
        c = decided[item["item_key"]]
        conn.execute(
            """INSERT INTO items (item_key, zotero_version, item_type, tags, date_added, title, attachment_key,
                   sha256_zotero, mime_wrapped, eligible, ineligible_reason, shared_pdf, in_zotero, sha256_read)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,?)
               ON CONFLICT(item_key) DO UPDATE SET zotero_version=excluded.zotero_version,
                   item_type=excluded.item_type, tags=excluded.tags, date_added=excluded.date_added,
                   title=excluded.title, attachment_key=excluded.attachment_key,
                   sha256_zotero=excluded.sha256_zotero, mime_wrapped=excluded.mime_wrapped,
                   eligible=excluded.eligible, ineligible_reason=excluded.ineligible_reason,
                   shared_pdf=excluded.shared_pdf, in_zotero=1, sha256_read=excluded.sha256_read""",
            (item["item_key"], item.get("version"), item.get("item_type"), json.dumps(item.get("tags") or []),
             item.get("date_added"), item.get("title"), c.attachment_key, c.sha256_zotero, int(c.mime_wrapped),
             int(c.reason is None), c.reason, int(c.reason == SHARED_PDF), c.sha256_read))
    # A wrong_pdf hold is cleared once the attachment is another PDF, and a release
    # (`ingest release`) lapses then too, so the new PDF goes through the gate again.
    for table in ("attachment_holds", "attachment_releases"):
        for row in conn.execute(f"SELECT item_key, sha256_read FROM {table}").fetchall():
            now = decided.get(row["item_key"])
            if now is None or row["sha256_read"] not in (now.sha256_read, now.sha256_zotero):
                conn.execute(f"DELETE FROM {table} WHERE item_key = ?", (row["item_key"],))
    gone = [r["item_key"] for r in conn.execute("SELECT item_key FROM items WHERE in_zotero = 1")
            if r["item_key"] not in present]
    conn.executemany("UPDATE items SET in_zotero = 0 WHERE item_key = ?", [(k,) for k in gone])
    conn.commit()
    return gone


def update_mismatches(conn: sqlite3.Connection, mismatches: Dict[str, Tuple[str, ...]]) -> List[Tuple[str, List[str]]]:
    """Store each corpus paper's metadata mismatch list; return the non-empty ones that changed."""
    changed = []
    for key, fields in sorted(mismatches.items()):
        row = conn.execute("SELECT metadata_mismatch FROM items WHERE item_key = ?", (key,)).fetchone()
        if row is None:
            continue   # a JSON whose item is not in Zotero: nothing to compare against
        new = list(fields)
        old = json.loads(row["metadata_mismatch"]) if row["metadata_mismatch"] is not None else None
        if new and new != old:
            changed.append((key, new))
        conn.execute("UPDATE items SET metadata_mismatch = ? WHERE item_key = ?", (json.dumps(new), key))
    conn.commit()
    return changed


def record_wrong_pdf(conn: sqlite3.Connection, key: str, sha256_read: Optional[str], outcome: str,
                     score: Optional[float], checked_at: Optional[str], commit: bool = True) -> None:
    """Hold a paper whose PDF failed the right-paper check, on that PDF."""
    conn.execute("""INSERT INTO attachment_holds (item_key, sha256_read, outcome, score, checked_at) VALUES (?,?,?,?,?)
                    ON CONFLICT(item_key) DO UPDATE SET sha256_read=excluded.sha256_read, outcome=excluded.outcome,
                    score=excluded.score, checked_at=excluded.checked_at""",
                 (key, sha256_read, outcome, score, checked_at))
    if commit:
        conn.commit()


def wrong_pdf_holds(conn: Optional[sqlite3.Connection]) -> Dict[str, str]:
    """Item key -> the `sha256_read` its wrong_pdf hold was set on. Empty for a database from before version 2
    (a dry run opens it read-only, unmigrated)."""
    if conn is None or not _has_table(conn, "attachment_holds"):
        return {}
    return {r["item_key"]: r["sha256_read"] for r in conn.execute("SELECT item_key, sha256_read FROM attachment_holds")
            if r["sha256_read"]}


def release_wrong_pdf(conn: sqlite3.Connection, keys: Iterable[str], released_at: str) -> List[str]:
    """`zotwise ingest release`: clear each key's wrong_pdf hold and accept the PDF it was set on, so the gate
    passes that file from now on. Returns the keys released; a key with no hold is left alone."""
    released = []
    for key in dict.fromkeys(keys):
        row = conn.execute("SELECT sha256_read FROM attachment_holds WHERE item_key = ?", (key,)).fetchone()
        if row is None:
            continue
        conn.execute("""INSERT INTO attachment_releases (item_key, sha256_read, released_at) VALUES (?,?,?)
                        ON CONFLICT(item_key) DO UPDATE SET sha256_read=excluded.sha256_read,
                        released_at=excluded.released_at""", (key, row["sha256_read"], released_at))
        conn.execute("DELETE FROM attachment_holds WHERE item_key = ?", (key,))
        released.append(key)
    conn.commit()
    return released


def attachment_releases(conn: Optional[sqlite3.Connection]) -> Dict[str, str]:
    """Item key -> the `sha256_read` accepted by `ingest release`. Empty when the table is not there yet (a
    database opened read-only before its first read-write connection)."""
    if conn is None or not _has_table(conn, "attachment_releases"):
        return {}
    return {r["item_key"]: r["sha256_read"] for r in conn.execute(
        "SELECT item_key, sha256_read FROM attachment_releases") if r["sha256_read"]}


def get_meta(conn: sqlite3.Connection, key: str) -> Optional[str]:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, value))
    conn.commit()


def verified_keys(conn: Optional[sqlite3.Connection], version: str) -> Set[str]:
    """Item keys with a kept extraction (ok or model mismatch) at this version. A current-version JSON
    for any other key is unverified."""
    if conn is None:
        return set()
    return {r["item_key"] for r in conn.execute(
        "SELECT DISTINCT item_key FROM extractions WHERE skill_version = ? AND outcome IN ('ok', 'model_mismatch')",
        (version,))}


def record_extraction(conn: sqlite3.Connection, row: Dict[str, Any], commit: bool = True) -> None:
    cols = ("run_id", "item_key", "skill_version", "json_path", "model_requested", "effort", "models_served",
            "model_mismatch", "sha256_zotero", "sha256_read", "extracted_at", "outcome", "reason")
    values = [json.dumps(row[c]) if c == "models_served" else row.get(c) for c in cols]
    conn.execute(f"INSERT INTO extractions ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", values)
    if commit:
        conn.commit()


def record_failure(conn: sqlite3.Connection, key: str, version: str, reason: str,
                   commit: bool = True) -> Tuple[int, bool]:
    """Count one failure at this skill version. Returns (count, held)."""
    row = conn.execute("SELECT count FROM failures WHERE item_key = ? AND skill_version = ?", (key, version)).fetchone()
    count = (row["count"] if row else 0) + 1
    held = count >= HOLD_AFTER
    conn.execute("""INSERT INTO failures (item_key, skill_version, count, last_reason, held) VALUES (?,?,?,?,?)
                    ON CONFLICT(item_key, skill_version) DO UPDATE SET count=excluded.count,
                    last_reason=excluded.last_reason, held=excluded.held""", (key, version, count, reason, int(held)))
    if commit:
        conn.commit()
    return count, held


def record_refusal(conn: sqlite3.Connection, key: str, version: str, model: str, reason: str,
                   commit: bool = True) -> Tuple[int, bool]:
    """Count one refusal at this skill version and model. Returns (count, held)."""
    row = conn.execute("SELECT count FROM refusals WHERE item_key = ? AND skill_version = ? AND model = ?",
                       (key, version, model)).fetchone()
    count = (row["count"] if row else 0) + 1
    held = count >= HOLD_AFTER_REFUSALS
    conn.execute("""INSERT INTO refusals (item_key, skill_version, model, count, last_reason, held)
                    VALUES (?,?,?,?,?,?) ON CONFLICT(item_key, skill_version, model) DO UPDATE SET
                    count=excluded.count, last_reason=excluded.last_reason, held=excluded.held""",
                 (key, version, model, count, reason, int(held)))
    if commit:
        conn.commit()
    return count, held


def held_keys(conn: Optional[sqlite3.Connection], version: str) -> Set[str]:
    """Papers held at this version, for failures or for refusals."""
    return failure_held_keys(conn, version) | refusal_held_keys(conn, version)


def failure_held_keys(conn: Optional[sqlite3.Connection], version: str) -> Set[str]:
    if conn is None:
        return set()
    return {r["item_key"] for r in conn.execute(
        "SELECT item_key FROM failures WHERE held = 1 AND skill_version = ?", (version,))}


def _no_refusals(conn: sqlite3.Connection) -> bool:
    """A dry run or `status` opens the database read-only, so one from before the refusals table has none."""
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'refusals'").fetchone() is None


def refusal_held_keys(conn: Optional[sqlite3.Connection], version: str) -> Set[str]:
    if conn is None or _no_refusals(conn):
        return set()
    return {r["item_key"] for r in conn.execute(
        "SELECT item_key FROM refusals WHERE held = 1 AND skill_version = ?", (version,))}


def refusal_holds(conn: Optional[sqlite3.Connection], version: str) -> Dict[str, List[str]]:
    """Each paper held for refusals at this version, with the models it is held on, sorted."""
    if conn is None or _no_refusals(conn):
        return {}
    out: Dict[str, List[str]] = {}
    for r in conn.execute("SELECT item_key, model FROM refusals WHERE held = 1 AND skill_version = ? "
                          "ORDER BY item_key, model", (version,)):
        out.setdefault(r["item_key"], []).append(r["model"])
    return out


def held_models(conn: Optional[sqlite3.Connection], key: str, version: str) -> Set[str]:
    """The models one paper is held on for refusals at this version (the refusal fallback passes over them)."""
    if conn is None or _no_refusals(conn):
        return set()
    return {r["model"] for r in conn.execute(
        "SELECT model FROM refusals WHERE held = 1 AND item_key = ? AND skill_version = ?", (key, version))}


def refused_models(conn: Optional[sqlite3.Connection], version: str) -> Dict[str, Set[str]]:
    """Each paper with a refusal count at this version, with every model that refused it, held or not."""
    if conn is None or _no_refusals(conn):
        return {}
    out: Dict[str, Set[str]] = {}
    for r in conn.execute("SELECT item_key, model FROM refusals WHERE count > 0 AND skill_version = ?", (version,)):
        out.setdefault(r["item_key"], set()).add(r["model"])
    return out


def refused_keys(conn: Optional[sqlite3.Connection], version: str) -> Set[str]:
    """Every paper with a refusal count at this version, held or not, extracted or not. Callers
    that want only papers not extracted take out queue.extracted_keys."""
    if conn is None or _no_refusals(conn):
        return set()
    return {r["item_key"] for r in conn.execute(
        "SELECT DISTINCT item_key FROM refusals WHERE count > 0 AND skill_version = ?", (version,))}


def clear_holds(conn: sqlite3.Connection, keys: Iterable[str], version: str) -> List[str]:
    """Release held papers at this version. Only the held flag changes: the count stays, so
    the paper gets one more try and a further failure holds it again (a release
    is not a reset of the count)."""
    released = []
    for key in keys:
        cur = conn.execute("UPDATE failures SET held = 0 WHERE item_key = ? AND skill_version = ? "
                           "AND held = 1", (key, version))
        # A refusal hold is released the same way: the flag only, the count stays.
        cur2 = conn.execute("UPDATE refusals SET held = 0 WHERE item_key = ? AND skill_version = ? "
                            "AND held = 1", (key, version))
        if cur.rowcount or cur2.rowcount:
            released.append(key)
    conn.commit()
    return released


def latest_extractions(conn: sqlite3.Connection) -> Dict[str, sqlite3.Row]:
    """The newest extraction row per item key that produced a kept JSON (ok or model mismatch)."""
    rows = conn.execute("""SELECT * FROM extractions WHERE outcome IN ('ok', 'model_mismatch')
                           AND id IN (SELECT MAX(id) FROM extractions
                                      WHERE outcome IN ('ok', 'model_mismatch') GROUP BY item_key)""")
    return {r["item_key"]: r for r in rows}


def _set_aside(row: sqlite3.Row) -> bool:
    """A model-mismatch row whose JSON a rerun moved to _invalid/: the paper's earlier JSON stayed its newest."""
    return bool(row["model_mismatch"]) and "/_invalid/" in (row["json_path"] or "")


def rerun_mismatches(conn: Optional[sqlite3.Connection]) -> Dict[str, List[str]]:
    """Papers whose last rerun ended in a model mismatch (moved to _invalid/), with the models served. Their newest
    JSON is still the one the rerun meant to replace, so a selection by that JSON would pick them again and again."""
    if conn is None or not _has_table(conn, "extractions"):
        return {}
    return {k: json.loads(r["models_served"] or "[]") for k, r in latest_extractions(conn).items() if _set_aside(r)}


def pdf_changed(conn: sqlite3.Connection) -> List[str]:
    """Items whose current Zotero file differs from the one hashed at extraction."""
    latest = latest_extractions(conn)
    out = []
    for row in conn.execute("SELECT item_key, sha256_zotero FROM items WHERE in_zotero = 1"):
        ext = latest.get(row["item_key"])
        if ext is not None and ext["sha256_zotero"] and row["sha256_zotero"] != ext["sha256_zotero"]:
            out.append(row["item_key"])
    return sorted(out)


def status(conn: sqlite3.Connection, version: str, extracted: Optional[Set[str]] = None) -> Dict[str, Any]:
    """Everything `ingest status` lists. `extracted` (queue.extracted_keys) keeps extracted papers out of the
    hold lists, the shared-PDF one included (holds matter only for papers not extracted); every refusal count is
    listed all the same, each row saying whether the paper is extracted, so which papers a model refused can
    always be looked up."""
    latest = latest_extractions(conn)
    done = extracted or set()
    q = conn.execute
    return {
        "held": [dict(r) for r in q("SELECT item_key, count, last_reason FROM failures WHERE held = 1 "
                                    "AND skill_version = ? ORDER BY item_key", (version,)) if r["item_key"] not in done],
        "failures": [dict(r) for r in q("SELECT item_key, skill_version, count, last_reason, held FROM failures "
                                        "WHERE count > 0 ORDER BY skill_version, item_key")],
        # Refused papers and refusal holds, apart from failures.
        "refused": [] if _no_refusals(conn) else [
            {**dict(r), "extracted": r["item_key"] in done}
            for r in q("SELECT item_key, model, count, last_reason, held FROM refusals "
                       "WHERE count > 0 AND skill_version = ? ORDER BY item_key, model", (version,))],
        # (key, models held on), papers not extracted only.
        "refusal_held": [(k, m) for k, m in refusal_holds(conn, version).items() if k not in done],
        # A mismatch a rerun set aside is not the paper's JSON: listed apart, as the rerun selections skip it.
        "model_mismatches": sorted((k, json.loads(r["models_served"] or "[]")) for k, r in latest.items()
                                   if r["model_mismatch"] and not _set_aside(r)),
        "rerun_mismatches": sorted(rerun_mismatches(conn).items()),
        "pdf_changed": pdf_changed(conn),
        "metadata_mismatches": [(r["item_key"], json.loads(r["metadata_mismatch"])) for r in q(
            "SELECT item_key, metadata_mismatch FROM items WHERE metadata_mismatch IS NOT NULL "
            "AND metadata_mismatch != '[]' ORDER BY item_key")],
        "not_in_zotero": [r["item_key"] for r in q("SELECT item_key FROM items WHERE in_zotero = 0 ORDER BY item_key")],
        # A hold too, so papers not extracted only, as the hold lists above.
        "shared_pdf": [r["item_key"] for r in q("SELECT item_key FROM items WHERE shared_pdf = 1 ORDER BY item_key")
                       if r["item_key"] not in done],
        # Held by the attachment gate, with the title score it got.
        "wrong_pdf": [] if not _has_table(conn, "attachment_holds") else [
            dict(r) for r in q("SELECT item_key, score, checked_at FROM attachment_holds ORDER BY item_key")],
        # Released by `ingest release`: the gate passes these files.
        "released": [] if not _has_table(conn, "attachment_releases") else [
            dict(r) for r in q("SELECT item_key, released_at FROM attachment_releases ORDER BY item_key")],
    }
