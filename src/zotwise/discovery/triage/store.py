"""Triage's tables in the candidates store.

`triage` is the table's first form; this adds its later columns (effort, skill version, tokens, run id; the route
goes in its `mode` column) and the tables triage needs besides:

- `triage_failures`: per candidate and prompt hash, how many attempts gave no valid line; at 2 the candidate
  is no longer due and is listed as could not triage.
- `triage_batches`: every Message Batch submitted, so a stopped run resumes it by id and its candidates are
  not submitted twice; `alias_map` (discovery store version 10) is the ids its candidates were sent under.
- `trial_samples`, `trial_verdicts`, `trial_usage`: the trial's named samples (a sample drawn from reading
  ticks also carries each paper's stratum and the population it stands for), its verdicts (kept apart from
  `triage`: trial verdicts are never labels) and its token and time counts per configuration and skill version
  (rows from before the version was kept are `0.1.1`), and by the arm's inputs (`variant`, '' when the trial
  compares configurations); an arm judged against an interests file records its name and content hash.

Cache accounting: every triage and trial row carries the four usage counts of its request
(uncached input, cache writes, cache reads, output); a subscription session's counts are shared evenly over its
verdicts. `trial_usage` also counts requests (Batch API requests, or sessions) and how many read from cache.

Added in place on open, like the store's other added columns; nothing else in the store changes.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

TABLES = """
CREATE TABLE IF NOT EXISTS triage_failures (
    cand_id INTEGER,
    prompt_hash TEXT,
    fails INTEGER,
    reason TEXT,
    time TEXT,
    PRIMARY KEY (cand_id, prompt_hash)
);
CREATE TABLE IF NOT EXISTS triage_batches (
    batch_id TEXT PRIMARY KEY,
    run_id TEXT,
    purpose TEXT,                 -- triage or trial
    sample TEXT,                  -- the trial sample's name; NULL for triage
    model TEXT,
    effort TEXT,
    prompt_hash TEXT,
    skill_version TEXT,
    cand_ids TEXT,                -- JSON list
    alias_map TEXT,               -- JSON {alias: cand_id}; NULL for a batch sent before aliases (version 10)
    submitted_at TEXT,
    ended_at TEXT,
    status TEXT                   -- submitting (an intent), submitted, collected, abandoned
);
CREATE TABLE IF NOT EXISTS trial_samples (
    name TEXT,
    cand_id INTEGER,
    position INTEGER,             -- order in the sample; --limit N takes the first N
    band INTEGER,                 -- score band 1 (lowest) to 10
    title_only INTEGER,
    score REAL,
    model_version TEXT,
    created_at TEXT,
    PRIMARY KEY (name, cand_id)
);
CREATE TABLE IF NOT EXISTS trial_verdicts (
    sample TEXT,
    model TEXT,
    effort TEXT,
    route TEXT,
    skill_version TEXT,           -- the paper-triage skill that gave the verdict
    variant TEXT DEFAULT '',      -- the trial arm's inputs (B, C, D); '' for a configuration trial
    cand_id INTEGER,
    verdict TEXT,                 -- close, adjacent, not (read, not from 0.3.0); NULL when it could not be triaged
    reason TEXT,
    hubs TEXT,
    batch_id TEXT,
    time TEXT,
    PRIMARY KEY (sample, model, effort, route, skill_version, variant, cand_id)
);
CREATE TABLE IF NOT EXISTS trial_usage (
    sample TEXT,
    model TEXT,
    effort TEXT,
    route TEXT,
    skill_version TEXT,
    variant TEXT DEFAULT '',
    run_id TEXT,
    sessions INTEGER,
    candidates INTEGER,
    input_tokens INTEGER,
    cache_creation_input_tokens INTEGER,
    cache_read_input_tokens INTEGER,
    output_tokens INTEGER,
    seconds REAL,
    PRIMARY KEY (sample, model, effort, route, skill_version, variant, run_id)
);
"""
USAGE_KEYS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
# Our flat key -> the API's key inside `usage.cache_creation` (the 1-hour cache).
SPLIT_KEYS = {"cache_creation_5m_input_tokens": "ephemeral_5m_input_tokens",
              "cache_creation_1h_input_tokens": "ephemeral_1h_input_tokens"}
TRIAGE_ADDED = {"effort": "TEXT", "skill_version": "TEXT", "tokens_in": "INTEGER", "tokens_out": "INTEGER",
                "run_id": "TEXT", **{k: "INTEGER" for k in USAGE_KEYS}}
TRIAL_VERDICTS_ADDED = {k: "INTEGER" for k in USAGE_KEYS}
# The interests file an arm judged against, by name and content hash, so each verdict traces to its version.
TRIAL_USAGE_ADDED = {"requests": "INTEGER", "requests_cache_read": "INTEGER", "interests_file": "TEXT",
                     "interests_sha256": "TEXT"}
# A sample drawn from reading ticks: each paper's stratum and the population that stratum stands for.
SAMPLES_ADDED = {"stratum": "TEXT", "population": "REAL"}
BATCHES_ADDED = {"alias_map": "TEXT"}
FAILS_TO_GIVE_UP = 2
# Trial rows written before skill versions were kept were all made by this skill.
FIRST_TRIAL_SKILL = "0.1.1"


def _add_columns_if_present(conn: sqlite3.Connection, table: str, cols: Mapping[str, str]) -> None:
    """Adds later columns to a table that exists, so a migration that copies it carries them."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone():
        _add_columns(conn, table, cols)


def _add_columns(conn: sqlite3.Connection, table: str, cols: Mapping[str, str]) -> None:
    have = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    for col, kind in cols.items():
        if col not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")


def _create_tables(conn: sqlite3.Connection) -> None:
    """TABLES one statement at a time with `execute`: `executescript` commits first, which would end the
    transaction a rebuild runs in."""
    statement = ""
    for line in TABLES.splitlines(keepends=True):
        statement += line
        # A comment may hold a semicolon, so a statement ends where SQLite says it is complete.
        if sqlite3.complete_statement(statement):
            conn.execute(statement)
            statement = ""


def _rekey(conn: sqlite3.Connection, table: str, column: str, value: str) -> None:
    """Moves a trial table made before `column` joined its primary key into the current layout (SQLite cannot
    change a key in place), every existing row getting `value`. Rename, recreate, copy and drop run in one
    explicit transaction, so a stop between them leaves the old table as it was."""
    have = [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]
    if not have or column in have:
        return
    if conn.in_transaction:
        conn.commit()
    old = f"{table}_before_{'skill' if column == 'skill_version' else column}"
    conn.execute("BEGIN")
    try:
        conn.execute(f"ALTER TABLE {table} RENAME TO {old}")
        _create_tables(conn)
        _add_columns(conn, table, TRIAL_VERDICTS_ADDED if table == "trial_verdicts" else TRIAL_USAGE_ADDED)
        cols = ", ".join(have)
        conn.execute(f"INSERT INTO {table} ({cols}, {column}) SELECT {cols}, ? FROM {old}", (value,))
        conn.execute(f"DROP TABLE {old}")
    except BaseException:
        conn.rollback()
        raise
    conn.commit()


def _key_skill_version(conn: sqlite3.Connection, table: str) -> None:
    """A trial table made before skill versions: the version joins the primary key, FIRST_TRIAL_SKILL for every
    existing row."""
    _rekey(conn, table, "skill_version", FIRST_TRIAL_SKILL)


def _key_variant(conn: sqlite3.Connection, table: str) -> None:
    """As _key_skill_version, for the trial arm: `variant` joins the primary key, '' for every existing row."""
    _rekey(conn, table, "variant", "")


def ensure_tables(conn: sqlite3.Connection) -> None:
    _add_columns_if_present(conn, "trial_verdicts", TRIAL_VERDICTS_ADDED)
    _add_columns_if_present(conn, "trial_usage", TRIAL_USAGE_ADDED)
    for table in ("trial_verdicts", "trial_usage"):
        _key_skill_version(conn, table)
        _key_variant(conn, table)
    conn.executescript(TABLES)
    _add_columns(conn, "triage", TRIAGE_ADDED)
    _add_columns(conn, "triage_batches", BATCHES_ADDED)
    _add_columns(conn, "trial_verdicts", TRIAL_VERDICTS_ADDED)
    _add_columns(conn, "trial_usage", TRIAL_USAGE_ADDED)
    _add_columns(conn, "trial_samples", SAMPLES_ADDED)
    conn.commit()


@dataclass(frozen=True)
class Verdict:
    """One validated output line."""

    cand_id: int
    verdict: str
    reason: str
    hubs: Tuple[str, ...] = ()


@dataclass
class Usage:
    """Token counts as reported (stream-json result event or the API's usage); missing counts are 0."""

    input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    cache_read_input_tokens: int = 0
    output_tokens: int = 0
    # The cache writes split by cache, when the API reports it (priced per cache; not stored in rows).
    cache_creation_5m_input_tokens: int = 0
    cache_creation_1h_input_tokens: int = 0

    def add(self, raw: Optional[Mapping[str, Any]]) -> None:
        raw = raw or {}
        found = raw.get("cache_creation")
        nested: Mapping[str, Any] = found if isinstance(found, Mapping) else {}
        for k in (*USAGE_KEYS, *SPLIT_KEYS):
            v = raw.get(k, nested.get(SPLIT_KEYS[k]) if k in SPLIT_KEYS else None)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                setattr(self, k, getattr(self, k) + int(v))

    @property
    def tokens_in(self) -> int:
        return self.input_tokens + self.cache_creation_input_tokens + self.cache_read_input_tokens

    def as_dict(self) -> Dict[str, int]:
        return {k: getattr(self, k) for k in (*USAGE_KEYS, *SPLIT_KEYS)}

    def share(self, n: int) -> "Usage":
        """This usage split evenly over n verdicts (a subscription session's), rounded down."""
        n = max(1, n)
        return Usage(*(getattr(self, k) // n for k in USAGE_KEYS))


@dataclass
class CacheStats:
    """Per route and configuration: requests (Batch API requests or sessions), how many read anything from
    cache, and their summed usage."""

    requests: int = 0
    with_read: int = 0
    usage: Usage = field(default_factory=Usage)

    def add(self, one: Usage, requests: int = 1, with_read: Optional[int] = None) -> None:
        self.requests += requests
        self.with_read += (int(one.cache_read_input_tokens > 0) if with_read is None else with_read)
        self.usage.add(one.as_dict())

    def merge(self, other: "CacheStats") -> None:
        self.add(other.usage, other.requests, other.with_read)


@dataclass(frozen=True)
class Provenance:
    """What every triage row records about how it was made."""

    model: str
    effort: str
    route: str
    skill_version: str
    prompt_hash: str
    run_id: str


def write_verdicts(conn: sqlite3.Connection, verdicts: Iterable[Verdict], prov: Provenance, batch_id: str,
                   usage: Mapping[int, Usage], now: str) -> int:
    """Store triage rows; `usage` gives each cand_id's usage. Clears their failure counts."""
    rows = []
    for v in verdicts:
        u = usage.get(v.cand_id, Usage())
        rows.append((v.cand_id, prov.prompt_hash, v.verdict, v.reason, json.dumps(list(v.hubs)), prov.model,
                     prov.route, batch_id, now, prov.effort, prov.skill_version, u.tokens_in, u.output_tokens,
                     prov.run_id, *[getattr(u, k) for k in USAGE_KEYS]))
    conn.executemany("INSERT OR REPLACE INTO triage (cand_id, prompt_hash, verdict, reason, hubs, model, mode, "
                     "batch_id, time, effort, skill_version, tokens_in, tokens_out, run_id, input_tokens, "
                     "cache_creation_input_tokens, cache_read_input_tokens, output_tokens) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.executemany("DELETE FROM triage_failures WHERE cand_id = ? AND prompt_hash = ?",
                     [(r[0], prov.prompt_hash) for r in rows])
    conn.commit()
    return len(rows)


def record_failures(conn: sqlite3.Connection, cand_ids: Iterable[int], prompt_hash: str, reason: str,
                    now: str) -> Dict[int, int]:
    """One more failed attempt for each; returns the count each now has."""
    out = {}
    for cid in cand_ids:
        row = conn.execute("SELECT fails FROM triage_failures WHERE cand_id = ? AND prompt_hash = ?",
                           (cid, prompt_hash)).fetchone()
        fails = (int(row[0]) if row else 0) + 1
        conn.execute("INSERT OR REPLACE INTO triage_failures (cand_id, prompt_hash, fails, reason, time) "
                     "VALUES (?,?,?,?,?)", (cid, prompt_hash, fails, reason, now))
        out[cid] = fails
    conn.commit()
    return out


def give_up(conn: sqlite3.Connection, cand_ids: Iterable[int], prompt_hash: str, reason: str, now: str) -> None:
    """No more attempts under this prompt hash (refused by every model): listed as could not triage at once."""
    conn.executemany("INSERT OR REPLACE INTO triage_failures (cand_id, prompt_hash, fails, reason, time) "
                     "VALUES (?,?,?,?,?)", [(c, prompt_hash, FAILS_TO_GIVE_UP, reason, now) for c in cand_ids])
    conn.commit()


def gave_up(conn: sqlite3.Connection, prompt_hash: str) -> List[sqlite3.Row]:
    """Candidates failed twice under this prompt hash: listed as could not triage."""
    return conn.execute("SELECT f.cand_id, f.reason, c.title, c.doi FROM triage_failures f JOIN candidates c "
                        "USING (cand_id) WHERE f.prompt_hash = ? AND f.fails >= ? ORDER BY f.cand_id",
                        (prompt_hash, FAILS_TO_GIVE_UP)).fetchall()


@dataclass
class BatchRecord:
    batch_id: str
    run_id: str
    purpose: str
    model: str
    effort: str
    prompt_hash: str
    skill_version: str
    cand_ids: List[int] = field(default_factory=list)
    sample: Optional[str] = None
    aliases: Optional[Dict[int, int]] = None       # alias -> cand_id; None for a batch sent before aliases


def record_batch(conn: sqlite3.Connection, rec: BatchRecord, now: str) -> None:
    alias_map = None if rec.aliases is None else json.dumps({str(a): c for a, c in sorted(rec.aliases.items())})
    conn.execute("INSERT OR REPLACE INTO triage_batches (batch_id, run_id, purpose, sample, model, effort, "
                 "prompt_hash, skill_version, cand_ids, alias_map, submitted_at, status) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (rec.batch_id, rec.run_id, rec.purpose, rec.sample, rec.model, rec.effort, rec.prompt_hash,
                  rec.skill_version, json.dumps(rec.cand_ids), alias_map, now, "submitted"))
    conn.commit()


def pending_batches(conn: sqlite3.Connection, purpose: str) -> List[BatchRecord]:
    rows = conn.execute("SELECT * FROM triage_batches WHERE status = 'submitted' AND purpose = ? "
                        "ORDER BY submitted_at", (purpose,)).fetchall()
    return [BatchRecord(r["batch_id"], r["run_id"], r["purpose"], r["model"], r["effort"], r["prompt_hash"],
                        r["skill_version"], [int(x) for x in json.loads(r["cand_ids"] or "[]")], r["sample"],
                        _alias_map(r["alias_map"]))
            for r in rows]


def _alias_map(text: Optional[str]) -> Optional[Dict[int, int]]:
    return None if not text else {int(a): int(c) for a, c in json.loads(text).items()}


def close_batch(conn: sqlite3.Connection, batch_id: str, now: str) -> None:
    conn.execute("UPDATE triage_batches SET status = 'collected', ended_at = ? WHERE batch_id = ?", (now, batch_id))
    conn.commit()


def in_pending(conn: sqlite3.Connection, purpose: str) -> set:
    """cand_ids in a submitted batch not yet collected, or in an unsettled intent: not submitted again."""
    return {c for b in pending_batches(conn, purpose) + intents(conn, purpose) for c in b.cand_ids}


# ---- intents ------------------------------------------------------------------------------------------------------
#
# Before a submit, the batch's row is written with status `submitting` under a placeholder id (`intent:<id>`); the
# submit then turns that same row into the batch's, id and status, in one UPDATE. Unlike the JSONL stores, which
# append a second row, this store changes the intent in place, so a settled intent leaves no row of its own.

INTENT_PREFIX = "intent:"


def record_intent(conn: sqlite3.Connection, rec: BatchRecord, now: str) -> None:
    """`rec.batch_id` is the placeholder (INTENT_PREFIX); every other field is the batch's to be."""
    record_batch(conn, rec, now)
    conn.execute("UPDATE triage_batches SET status = 'submitting' WHERE batch_id = ?", (rec.batch_id,))
    conn.commit()


def intents(conn: sqlite3.Connection, purpose: str) -> List[BatchRecord]:
    """Intents with no batch yet, oldest first (their `batch_id` is the placeholder)."""
    rows = conn.execute("SELECT * FROM triage_batches WHERE status = 'submitting' AND purpose = ? "
                        "ORDER BY submitted_at", (purpose,)).fetchall()
    return [BatchRecord(r["batch_id"], r["run_id"], r["purpose"], r["model"], r["effort"], r["prompt_hash"],
                        r["skill_version"], [int(x) for x in json.loads(r["cand_ids"] or "[]")], r["sample"],
                        _alias_map(r["alias_map"]))
            for r in rows]


def intended_at(conn: sqlite3.Connection, intent_id: str) -> Optional[str]:
    row = conn.execute("SELECT submitted_at FROM triage_batches WHERE batch_id = ?", (intent_id,)).fetchone()
    return row["submitted_at"] if row is not None else None


def settle_intent(conn: sqlite3.Connection, intent_id: str, batch_id: Optional[str], now: str) -> None:
    """The intent becomes its batch (submitted), or, with no batch, is marked abandoned and its candidates are free."""
    if batch_id is None:
        conn.execute("UPDATE triage_batches SET status = 'abandoned', ended_at = ? WHERE batch_id = ?",
                     (now, intent_id))
    else:
        conn.execute("UPDATE triage_batches SET batch_id = ?, status = 'submitted', submitted_at = ? "
                     "WHERE batch_id = ?", (batch_id, now, intent_id))
    conn.commit()


def known_batch_ids(conn: sqlite3.Connection) -> set:
    return {r["batch_id"] for r in conn.execute("SELECT batch_id FROM triage_batches")
            if not str(r["batch_id"]).startswith(INTENT_PREFIX)}


def write_trial(conn: sqlite3.Connection, sample: str, model: str, effort: str, route: str, skill: str,
                verdicts: Sequence[Verdict], failed: Sequence[int], batch_id: str, now: str,
                usage: Optional[Mapping[int, Usage]] = None, variant: str = "") -> None:
    """Trial rows; `usage` gives each cand_id's usage where known (a failed request with a result has one)."""
    usage = usage or {}

    def counts(cid: int) -> List[int]:
        u = usage.get(cid, Usage())
        return [getattr(u, k) for k in USAGE_KEYS]
    rows = [(sample, model, effort, route, skill, variant, v.cand_id, v.verdict, v.reason, json.dumps(list(v.hubs)),
             batch_id, now, *counts(v.cand_id)) for v in verdicts]
    rows += [(sample, model, effort, route, skill, variant, c, None, None, "[]", batch_id, now, *counts(c))
             for c in failed]
    conn.executemany("INSERT OR REPLACE INTO trial_verdicts (sample, model, effort, route, skill_version, variant, "
                     "cand_id, verdict, reason, hubs, batch_id, time, input_tokens, cache_creation_input_tokens, "
                     "cache_read_input_tokens, output_tokens) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    conn.commit()


def add_trial_usage(conn: sqlite3.Connection, sample: str, model: str, effort: str, route: str, skill: str,
                    run_id: str, sessions: int, candidates: int, usage: Usage, seconds: float,
                    cache: Optional[CacheStats] = None, variant: str = "",
                    interests: Optional[Tuple[str, str]] = None) -> None:
    """Adds to this run's row for the configuration (a run may add to it more than once). `cache` counts the
    requests and those with a cache read; without it, each session is one request."""
    if cache is None:
        cache = CacheStats(sessions, sessions if usage.cache_read_input_tokens > 0 else 0)
    row = conn.execute("SELECT * FROM trial_usage WHERE sample = ? AND model = ? AND effort = ? AND route = ? "
                       "AND skill_version = ? AND variant = ? AND run_id = ?",
                       (sample, model, effort, route, skill, variant, run_id)).fetchone()
    keys = ("sessions", "candidates", "seconds", "requests", "requests_cache_read", *USAGE_KEYS)
    base = {k: (dict(row).get(k) or 0) if row else 0 for k in keys}
    vals = {"sessions": base["sessions"] + sessions, "candidates": base["candidates"] + candidates,
            "seconds": base["seconds"] + seconds, "requests": base["requests"] + cache.requests,
            "requests_cache_read": base["requests_cache_read"] + cache.with_read,
            **{k: base[k] + getattr(usage, k) for k in USAGE_KEYS}}
    name, digest = interests or (None, None)
    conn.execute("INSERT OR REPLACE INTO trial_usage (sample, model, effort, route, skill_version, variant, run_id, "
                 "sessions, candidates, input_tokens, cache_creation_input_tokens, cache_read_input_tokens, "
                 "output_tokens, seconds, requests, requests_cache_read, interests_file, interests_sha256) "
                 "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                 (sample, model, effort, route, skill, variant, run_id, vals["sessions"], vals["candidates"],
                  *[vals[k] for k in USAGE_KEYS], vals["seconds"], vals["requests"], vals["requests_cache_read"],
                  name, digest))
    conn.commit()
