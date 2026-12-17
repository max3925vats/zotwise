"""The candidates store, <data_dir>/discovery/discovery.sqlite.

Untracked. Created on first open with CREATE TABLE IF NOT EXISTS; a column added later goes in ADDED
and is added in place on open, existing rows keeping NULL (the refs caches' and the state database's way).
A change that needs more than a new column is a step in MIGRATIONS, run once by `PRAGMA user_version`.

A candidate merges with an existing row by DOI. Failing that, by normalised title plus first author
surname, but only when one side has no DOI: two different DOIs are two works (a preprint and its
journal version, say) even under one title. The title key is kept in an indexed column (`title_key`,
schema 2), so a merge is an index lookup, not a scan of the table.

`library_abstracts` and `library_topics` hold what OpenAlex says about library papers (abstracts, primary topics,
and each paper's OpenAlex ID, which `library_cites` counts against); `topic_lists` the topic
feed's list, when it was computed and under which rule; `bars` the prefilter's bars, one row per model
version.

Schema 3 clears `fetched_at` on library topic rows that have no OpenAlex ID, so the next library lookup asks
for them again and fills the ID (a row from before the column existed cannot tell "not asked" from "unknown").
Schema 4 adds `alert_messages`, one row per cached Scholar Alert message; CREATE TABLE IF NOT
EXISTS adds it to an older store, so its step has nothing to change.
Schema 5 adds the backlog's tables: `backlog_months` (harvest progress per account and month),
`backlog_windows` (one per triage date window), `backlog_batches` and `backlog_members` (ranked and check
batches, in triage order), and `backlog_state` (JSON values: oldest months, seeds, recall estimates). Created by
SCHEMA on open, so its step too has nothing to change.
Schema 6 adds the backfill: `backfill_months`, one row per (month, feed) unit of the harvest with
its run and counts, and `backlog_windows.source` (`alerts` or `backfill`), the window's dates unique per source.
Its step rebuilds `backlog_windows` under the new constraint, keeping every row and its `window_id` (so
`backlog_batches` still point at it), each marked `alerts`.
Schema 7 adds `fits` and `bars.base_version`. Schema 8 adds `s2_ids`: each seed DOI's
Semantic Scholar `paperId`, or none, and when it was asked; created by SCHEMA on open, so its step has nothing
to change. Schema 9 adds `findpapers_seeds`: per seed DOI and feed (`citation`, `s2_similar`), the
last ok run time and papers found; created by SCHEMA on open, so its step has nothing to change either.
Schema 11 adds the resolver's `alert_listings.match_note` and `resolved_from` (new columns), and the rematch's
cache, `alert_resolve` (one row per listing re-resolved, read only by the rematch) and `alert_resolve_runs` (one
row per pass, its requests); created on open, so its step has nothing to change.
Schema 12 adds `candidates.retracted` (NULL unknown, 0 not retracted, 1 retracted, 2 withdrawn), filled from what
the feeds already fetch, and `published_checked_at` and `published_source` (the preprints' published-version
lookup), and `alert_listings.confidence` and `alert_resolve.confidence` (how sure a match is, alerts/confidence.py);
new columns, so its step has nothing to change.
Schema 13 adds `held_for_explore` (lookback.py): the papers the weekly run's old two-year look-back pulled in,
held out of weekly triage and notes until the explore command takes them up; its step fills it once. It also adds
`store_state`, one value per key; `dry_run_cutover` is set on the first open that knows it (the step's time on an
older store): a dry run started after it never makes a paper due, one from before it still does; a collect-only
run's sightings always do.
`zotero_adds` records each ticked paper added to Zotero, or found there already (discovery/adds), so none is
added twice. `identifiers_from` is set the same way: from then on a candidate keeps its arXiv, PubMed and PMC IDs and ISBN (new
columns), which the no_identifier cut reads.
Schema 14 makes due once more the papers judged `not` under paper-triage 0.3.0 that were flagged as having no
identifier though they had one other than a DOI: their rows move to `triage_superseded`, once.
Schema 15 deletes, once, the hold, Zotero add and explore membership rows that merges made before they moved with a
merge left pointing at a merged-away candidate.
Schema 16 recomputes, once, `is_preprint` on candidates with a 10.1101 DOI (worktypes.py): a preprint when the stored
type is posted-content or preprint, or the DOI has bioRxiv's own shape; a Cold Spring Harbor journal DOI is not. A
flag never set stays unset unless the paper is a preprint.
Schema 17 adds `rank_unscored`: the backlog and backfill members a `backlog rank` or `backfill rank` tried and could
not score (nothing to embed), one row per member and the cold version it ranked under, so triage tells such a member
from one no rank has tried yet, and the text it had then, so a member that gains a title or abstract waits for a
rank again; created by SCHEMA on open, so its step has nothing to change.
Schema 18 adds `candidates.slimmed_at`, when the tidy shrank a below-bar, never-triaged paper to a seen record
(tidy.py), and `alert_messages.raw_removed_at`, when the tidy deleted a parsed message's cached .eml; both are ADDED
columns, NULL on every existing row, so its step has nothing to change.
"""

import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import AbstractSet, Any, Dict, Iterable, List, Optional, Set, Tuple

from ..refs.match import _fold
from ..refs.openalex import _bare_doi
from ..render.zotero_meta import normalize_for_compare
from .merge import drop_left_behind, merge_candidates

STORE_NAME = "discovery.sqlite"
SCHEMA_VERSION = 18
# The backlog match runs beside the scheduled runs, so two
# processes may write at once. A writer waits up to this long for the other's lock instead of failing.
BUSY_TIMEOUT_S = 60.0
RETRY_NONE_DAYS = 180     # a library paper OpenAlex had nothing for is asked again after this
# A citation seed (added in the last 90 days) OpenAlex had no ID for is asked again sooner, since
# OpenAlex often indexes a new paper a week or two after it appears and a seed lives only 90 days.
RETRY_NONE_SEED_DAYS = 7
# A Scholar Alert snippet stands in for an abstract; the candidate stays title only.
ALERT_SNIPPET = "alert_snippet"
# Runs of these kinds sight candidates the weekly run never takes up (due, enriched, scored, listed): the alert
# backlog, the backfill, and explore runs (discovery/explore), each of which triages its own.
BACKLOG_KINDS = ("backlog", "backfill", "explore")
_NOT_WEEKLY_KINDS = "('backlog', 'backfill', 'explore')"
# A backfill run id is `backfill-<YYYY-MM>-<feed>-<UTC stamp>`; its month, for a sighting aliased
# `g`, is this expression. Window membership and the per-month counts read it.
BACKFILL_RUN_PREFIX = "backfill-"
BACKFILL_MONTH = f"substr(g.run_id, {len(BACKFILL_RUN_PREFIX) + 1}, 7)"
# A candidate (aliased `c`) with at least one sighting from a run that is not a backlog, backfill or explore run. A
# sighting whose run row is missing (a run of an older zotwise wrote its row only when its feeds ended) counts as
# weekly.
WEEKLY_SIGHTING = ("EXISTS (SELECT 1 FROM sightings g_w LEFT JOIN runs r_w ON r_w.run_id = g_w.run_id "
                   "WHERE g_w.cand_id = c.cand_id AND COALESCE(r_w.kind, '') NOT IN " + _NOT_WEEKLY_KINDS + ")")
# Dry runs store, score and report what they see, but from the cutover on they never make a paper due: a paper is
# due only through a sighting of a real run, of a collect-only run (stored as kind `dry_run` with `collect` set in
# its counts: the hand flow triages what it collected), of a dry run started before the cutover, or of a run whose
# row is missing (a collect-only run writes its row when its feeds end; a real run writes its row at its start).
DRY_RUN_CUTOVER = "dry_run_cutover"
# When candidates started keeping identifiers other than the DOI: a DOI-less one first seen earlier may have one
# its source gave and the store did not keep.
IDENTIFIERS_FROM = "identifiers_from"


def _due_dry_run(r: str) -> str:
    """A sighting of a dry run `r` that makes a paper due: a collect-only run's, or one from before the cutover."""
    return (f"(json_extract(COALESCE({r}.counts, '{{}}'), '$.collect') = 1 OR julianday({r}.start) < "
            f"julianday((SELECT value FROM store_state WHERE key = '{DRY_RUN_CUTOVER}')))")


DUE_SIGHTING = ("EXISTS (SELECT 1 FROM sightings g_d LEFT JOIN runs r_d ON r_d.run_id = g_d.run_id "
                "WHERE g_d.cand_id = c.cand_id AND (r_d.kind IS NULL OR r_d.kind = 'run' OR (r_d.kind = 'dry_run' "
                f"AND {_due_dry_run('r_d')})))")
# The same rule for one sighting `g` joined to its run `r`: the Scholar Alert path's bar skip uses it.
DUE_RUN = f"(r.kind = 'run' OR (r.kind = 'dry_run' AND {_due_dry_run('r')}))"
NOT_HELD = "NOT EXISTS (SELECT 1 FROM held_for_explore h WHERE h.cand_id = c.cand_id)"


def not_slimmed(alias: str = "c") -> str:
    """The test that leaves seen records out, for a candidates table aliased `alias`."""
    return f"{alias}.slimmed_at IS NULL"


# A seen record (tidy.py) has lost its abstract, authors, venue and vector: enriching, scoring, centering, looking
# it up for a published version, queueing it for triage or listing it for the backlog, backfill or explore would
# either spend requests on a paper already judged or judge it on a title alone. Every query that picks candidates
# for one of those steps ANDs this in, so a reader written later has one name to reach for, not a column to
# remember. Only merging, and a new weekly Scholar Alert (feeds/scholar_alert.py), still touch one.
NOT_SLIMMED = not_slimmed()

SCHEMA = """
CREATE TABLE IF NOT EXISTS candidates (
    cand_id INTEGER PRIMARY KEY,
    doi TEXT UNIQUE,              -- lower case, no resolver prefix; NULL when unknown
    openalex_id TEXT,
    title TEXT,
    abstract TEXT,
    venue TEXT,
    issns TEXT,                   -- JSON list
    year INTEGER,
    pub_date TEXT,
    authors TEXT,                 -- JSON list of {"family", "given"}
    work_type TEXT,
    is_preprint INTEGER,
    abstract_source TEXT,         -- crossref, openalex, europepmc, alert_snippet; NULL for none
    title_only INTEGER,           -- 1 when there is no abstract
    first_seen TEXT,
    last_seen TEXT,
    in_library INTEGER
);
CREATE TABLE IF NOT EXISTS sightings (
    cand_id INTEGER,
    feed TEXT,
    detail TEXT,                  -- ISSN, topic, author, query, alert message id, seed paper
    first_seen TEXT,
    run_id TEXT,
    PRIMARY KEY (cand_id, feed, detail)
);
CREATE TABLE IF NOT EXISTS alert_listings (
    msg_uid TEXT,
    idx INTEGER,
    alert_date TEXT,
    alert_query TEXT,             -- the alert's query or author
    raw_title TEXT,
    raw_authors_venue TEXT,
    raw_snippet TEXT,
    resolved_url TEXT,
    cand_id INTEGER,
    match TEXT,                   -- doi_in_url, crossref, openalex, unmatched
    match_score REAL,
    PRIMARY KEY (msg_uid, idx)
);
CREATE TABLE IF NOT EXISTS alert_resolve (
    msg_uid TEXT,                 -- the listing it resolves (alert_listings' key)
    idx INTEGER,
    match TEXT, match_score REAL, doi TEXT, record TEXT, match_note TEXT, resolved_from TEXT,
    rank INTEGER,                 -- the title search rank of the result taken
    preprint_doi TEXT,            -- the preprint a published version replaced
    asked_at TEXT,
    PRIMARY KEY (msg_uid, idx)
);
CREATE TABLE IF NOT EXISTS alert_resolve_runs (
    started TEXT PRIMARY KEY,
    ended TEXT,
    listings INTEGER,
    outcome TEXT,                 -- done, stopped, gave_way, limit
    counts TEXT                   -- JSON: requests per service, page hosts answered and blocked
);
CREATE TABLE IF NOT EXISTS alert_messages (
    msg_uid TEXT PRIMARY KEY,     -- "<account tag>-<uidvalidity>-<uid>", as alert_listings.msg_uid
    account TEXT,                 -- account tag, never the address
    uidvalidity INTEGER,
    uid INTEGER,
    mailbox TEXT,
    message_id TEXT,              -- the Message-ID header; dedups across a UIDVALIDITY change
    alert_date TEXT,
    subject TEXT,
    kind TEXT,                    -- rel, art, kw, cit, unknown
    alert_query TEXT,             -- followed author or query
    path TEXT,                    -- the cached .eml, relative to data_dir
    fetched_at TEXT,
    parsed_at TEXT,
    parser_version INTEGER,
    listings INTEGER,
    status TEXT                   -- parsed, unparsed, not_alert, rejected; NULL until parsed
);
CREATE INDEX IF NOT EXISTS alert_messages_message_id ON alert_messages (message_id);
CREATE TABLE IF NOT EXISTS scores (
    cand_id INTEGER,
    model_version TEXT,
    features TEXT,                -- JSON: the prefilter's features
    score REAL,
    above_bar INTEGER,
    scored_at TEXT,
    PRIMARY KEY (cand_id, model_version)
);
CREATE TABLE IF NOT EXISTS triage (
    cand_id INTEGER,
    prompt_hash TEXT,
    verdict TEXT,
    reason TEXT,
    hubs TEXT,                    -- JSON list
    model TEXT,
    mode TEXT,                    -- subscription or batch_api
    batch_id TEXT,
    time TEXT,
    PRIMARY KEY (cand_id, prompt_hash)
);
CREATE TABLE IF NOT EXISTS shown (
    cand_id INTEGER,
    note_date TEXT,
    section TEXT,
    PRIMARY KEY (cand_id, note_date)
);
CREATE TABLE IF NOT EXISTS labels (
    cand_id INTEGER PRIMARY KEY,
    label TEXT,                   -- pos or neg
    weight REAL,
    source TEXT,                  -- zotero_save, tick, unsaved
    time TEXT
);
CREATE TABLE IF NOT EXISTS held_for_explore (
    cand_id INTEGER PRIMARY KEY,
    reason TEXT,                  -- lookback: every weekly sighting was the old look-back's
    held_at TEXT
);
CREATE TABLE IF NOT EXISTS zotero_adds (
    cand_id INTEGER PRIMARY KEY,
    item_key TEXT,                -- the Zotero item: the one created, or the one already there
    outcome TEXT,                 -- added, or already (in Zotero when ticked)
    added_at TEXT,
    note_file TEXT                -- the note the tick was read from, vault-relative
);
CREATE TABLE IF NOT EXISTS store_state (
    key TEXT PRIMARY KEY,
    value TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    kind TEXT,
    start TEXT,
    "end" TEXT,
    outcome TEXT,
    counts TEXT                   -- JSON: per feed and per stage
);
CREATE TABLE IF NOT EXISTS library_abstracts (
    doi TEXT PRIMARY KEY,
    abstract TEXT,                -- rebuilt from OpenAlex's inverted index; NULL when OpenAlex has none
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS library_topics (
    doi TEXT PRIMARY KEY,
    topic_id TEXT,                -- short OpenAlex ID (T1234) of the primary topic; NULL when none
    topic_name TEXT,
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS topic_lists (
    computed_at TEXT PRIMARY KEY,
    library_size INTEGER,         -- inventory items when computed; the list is redone 50 papers later
    topics TEXT                   -- JSON list of {"id", "name", "papers", "works_365", "ratio", "kept"}
);
CREATE TABLE IF NOT EXISTS backlog_months (
    account TEXT,                 -- account tag
    month TEXT,                   -- YYYY-MM
    found INTEGER,                -- UIDs the search returned
    cached INTEGER,               -- of those, UIDs now cached (or skipped as copies of cached messages)
    done_at TEXT,                 -- set when cached = found
    PRIMARY KEY (account, month)
);
CREATE TABLE IF NOT EXISTS backlog_windows (
    window_id INTEGER PRIMARY KEY,
    date_from TEXT,               -- alert dates (alerts) or publication months' days (backfill), inclusive
    date_to TEXT,
    status TEXT,                  -- open, stopped, checking, done
    stop_score REAL,              -- score of the last ranked candidate when the stopping rule fired (shown only;
                                  -- the check compares by its share of the ranking, kept in backlog_state)
    check_seed INTEGER,
    recall TEXT,                  -- JSON list of recall estimates
    created_at TEXT,
    source TEXT NOT NULL DEFAULT 'alerts',   -- alerts or backfill (schema 6)
    UNIQUE (source, date_from, date_to)
);
CREATE TABLE IF NOT EXISTS backlog_batches (
    batch_no INTEGER PRIMARY KEY, -- 1, 2, ... in triage order
    window_id INTEGER,
    kind TEXT,                    -- ranked or check
    run_id TEXT,
    prompt_hash TEXT,
    model_version TEXT,
    size INTEGER,
    score_hi REAL,
    score_lo REAL,
    close INTEGER,
    adjacent INTEGER,
    not_ INTEGER,
    failed INTEGER,
    share REAL,                   -- ranked: share close or adjacent over the last two ranked batches pooled
    wilson_upper REAL,            -- its Wilson 95 percent upper bound
    route TEXT,                   -- subscription or batch_api
    usd REAL,                     -- Batch API spend of this batch, as priced when stored
    started_at TEXT,
    done_at TEXT
);
CREATE TABLE IF NOT EXISTS backlog_members (
    batch_no INTEGER,
    cand_id INTEGER,
    rank INTEGER,
    PRIMARY KEY (batch_no, cand_id)
);
CREATE TABLE IF NOT EXISTS backfill_months (
    month TEXT,                   -- YYYY-MM
    feed TEXT,                    -- feed name
    run_id TEXT,                  -- the backfill run of this unit
    requests INTEGER,
    items INTEGER,
    new INTEGER,
    in_library INTEGER,
    error TEXT,                   -- last failure, NULL when done
    done_at TEXT,
    PRIMARY KEY (month, feed)
);
CREATE TABLE IF NOT EXISTS rank_unscored (
    cand_id INTEGER,
    model_version TEXT,           -- the cold version the rank scored under
    tried_at TEXT,
    text TEXT,                    -- the title and abstract it had then: a mark lapses once they change
    PRIMARY KEY (cand_id, model_version)
);
CREATE TABLE IF NOT EXISTS backlog_state (
    key TEXT PRIMARY KEY,
    value TEXT                    -- JSON
);
CREATE TABLE IF NOT EXISTS s2_ids (
    doi TEXT PRIMARY KEY,
    paper_id TEXT,                -- Semantic Scholar paperId; NULL when it knew none (asked again after 180 days)
    fetched_at TEXT
);
CREATE TABLE IF NOT EXISTS findpapers_seeds (
    doi TEXT,                     -- the seed's DOI (a library item added in the last 90 days)
    feed TEXT,                    -- citation or s2_similar
    last_ok TEXT,                 -- when this seed's request last succeeded
    found INTEGER,                -- papers that request returned
    PRIMARY KEY (doi, feed)
);
CREATE TABLE IF NOT EXISTS fits (
    fit_id TEXT PRIMARY KEY,      -- learned-<fit date>-<hash>, `-gb` when the boosted model is the one in use
    kind TEXT,                    -- run (a weekly run's fit) or manual (`discovery fit`)
    run_id TEXT,
    base_version TEXT,            -- the cold model_version the features were computed under
    fitted_at TEXT,
    pos_weight REAL,
    neg_weight REAL,
    n_pos INTEGER,
    n_neg INTEGER,
    n_unknown_cites INTEGER,      -- labelled candidates with a DOI whose `cites` is unknown
    features TEXT,                -- JSON list: the feature order
    c REAL,                       -- the chosen regularisation (logistic)
    model TEXT,                   -- JSON parameters of the logistic model (never a pickle)
    model_kind TEXT,              -- logistic or boosted: which model this row's score and bar are
    bar REAL,
    oof_recall REAL,
    oof_recall_title_only REAL,
    oof_log_loss REAL,
    week_run_id TEXT,             -- the run whose first sightings are last week's candidates
    week_candidates INTEGER,
    share_learned REAL,
    share_cold REAL,
    week_kept INTEGER,            -- last week's candidates this fit's bar keeps
    shadow TEXT,                  -- JSON: the other model's log loss, recall, bar and kept count
    qualifies INTEGER,
    reason TEXT,                  -- why it does not qualify, one line; NULL when it does
    active_from TEXT              -- when it became the score in use; NULL when never
);
CREATE TABLE IF NOT EXISTS bars (
    model_version TEXT PRIMARY KEY,
    kind TEXT,                    -- cold or learned
    bar_title_abstract REAL,
    bar_title_only REAL,
    n_title_abstract INTEGER,     -- library vectors the bar was computed over, per kind
    n_title_only INTEGER,
    computed_at TEXT
);
"""
# Columns added after the store was first created, per table: {table: {column: type}}.
ADDED: Dict[str, Dict[str, str]] = {
    "candidates": {"title_key": "TEXT", "library_cites": "INTEGER", "enriched_at": "TEXT",
                   "primary_topic_id": "TEXT",    # short OpenAlex ID of the primary topic
                   "language": "TEXT",            # OpenAlex `language`, ISO 639-1 (the language cut)
                   # A published version's preprint DOI; the flag and the library item's title when that preprint
                   # is in the library, so the notes can say so.
                   "preprint_doi": "TEXT", "library_has_preprint": "INTEGER", "library_preprint_title": "TEXT",
                   # NULL unknown, 0 not retracted, 1 retracted, 2 withdrawn (the retracted cut). Only ever raised.
                   "retracted": "INTEGER",
                   # When a published version was last looked for (a preprint), or found (the published version
                   # that took a preprint in), and which source found it (preprints.py).
                   "published_checked_at": "TEXT", "published_source": "TEXT",
                   # Identifiers other than the DOI, kept from IDENTIFIERS_FROM on (the no_identifier cut).
                   "arxiv_id": "TEXT", "pmid": "TEXT", "pmcid": "TEXT", "isbn": "TEXT",
                   # When the paper became a seen record: identifiers, title and dates kept, its text and vector
                   # dropped, left out of everything but merging (tidy.py). NULL for a full record.
                   "slimmed_at": "TEXT"},
    "library_topics": {"openalex_id": "TEXT"},
    # What each Sunday note lists, so later runs find a saved paper's line by its DOI, and
    # `moved` (the day its line went to Added to library, or `missing` when the line was gone).
    "shown": {"doi": "TEXT", "note_file": "TEXT", "moved": "TEXT"},
    "topic_lists": {"rule": "INTEGER"},
    # Alert matching: the matched DOI and the matched record (a Candidate as JSON), so the feed stores the
    # OpenAlex or Crossref record without asking again.
    "alert_listings": {"doi": "TEXT", "record": "TEXT",
                       # The resolver's why (the identifier kind used, the ignored kind, what was followed), and
                       # the DOI or ID read before any following or preprint swap.
                       "match_note": "TEXT", "resolved_from": "TEXT",
                       # high, medium, low or suspect, for a matched listing (a suspect is left unmatched).
                       "confidence": "TEXT"},
    "alert_resolve": {"confidence": "TEXT"},
    # The alert sender check: the IMAP host the message was read from (from config at fetch; NULL
    # is Gmail), why a message was rejected, and the first Authentication-Results header's authserv-id and
    # dkim=pass domains (reported by `alerts status`; not personal).
    "alert_messages": {"host": "TEXT", "reject_reason": "TEXT", "authserv_id": "TEXT", "dkim_domains": "TEXT",
                       # When the tidy deleted the cached .eml of this parsed message; the row stays, so a fetch
                       # still skips it, and `alerts fetch --again` brings the file back.
                       "raw_removed_at": "TEXT"},
    # The centering means computed with each bar, float64 bytes, and the candidate vectors each
    # mean took in besides the library's.
    "bars": {"mean_title_abstract": "BLOB", "mean_title_only": "BLOB", "mean_cands_title_abstract": "INTEGER",
             "mean_cands_title_only": "INTEGER",
             # A learned bar: the cold version whose means it carries; NULL on a cold bar.
             "base_version": "TEXT"},
}
TABLES = ("candidates", "sightings", "alert_messages", "alert_listings", "alert_resolve", "alert_resolve_runs", "scores",
          "bars", "triage", "shown", "labels", "runs",
          "library_abstracts", "library_topics", "topic_lists", "backlog_months", "backlog_windows", "backlog_batches",
          "backlog_members", "backlog_state", "backfill_months", "fits", "s2_ids", "findpapers_seeds",
          "held_for_explore", "store_state", "zotero_adds", "rank_unscored")


def normalize_doi(doi: Optional[str]) -> Optional[str]:
    """The references normalisation (lower case, no resolver prefix); None for an empty value."""
    if not doi or not doi.strip():
        return None
    return _bare_doi(doi.strip()) or None


def title_key(title: Optional[str], surname: Optional[str]) -> Optional[str]:
    """Normalised title plus the first author's folded surname; None without both."""
    t = normalize_for_compare(title or "")
    s = _fold(surname or "")
    return f"{t}|{s}" if t and s else None


def _surname(authors: Optional[List[Dict[str, Any]]]) -> Optional[str]:
    if not authors:
        return None
    first = authors[0]
    return first.get("family") or first.get("name") or None


def _row_key(row: sqlite3.Row) -> Optional[str]:
    return title_key(row["title"], _surname(json.loads(row["authors"] or "[]")))


def _to_v2(conn: sqlite3.Connection) -> None:
    """Schema 2: fill the new `title_key` column for every stored candidate."""
    rows = conn.execute("SELECT cand_id, title, authors FROM candidates").fetchall()
    conn.executemany("UPDATE candidates SET title_key = ? WHERE cand_id = ?",
                     [(_row_key(r), r["cand_id"]) for r in rows])


def _to_v3(conn: sqlite3.Connection) -> None:
    """Schema 3: library topic rows without an OpenAlex ID become due again, so the ID gets filled."""
    conn.execute("UPDATE library_topics SET fetched_at = NULL WHERE openalex_id IS NULL")


def _to_v4(conn: sqlite3.Connection) -> None:
    """Schema 4: `alert_messages` is created by SCHEMA on open; no stored row changes."""


def _to_v5(conn: sqlite3.Connection) -> None:
    """Schema 5: the backlog tables are created by SCHEMA on open; no stored row changes."""


_WINDOW_COLUMNS = "window_id, date_from, date_to, status, stop_score, check_seed, recall, created_at"


def _to_v6(conn: sqlite3.Connection) -> None:
    """Schema 6: `backlog_windows` rebuilt with `source` and the dates unique per source (SQLite cannot change a
    constraint in place); every row kept with its `window_id`, marked `alerts`. `backfill_months` comes from
    SCHEMA."""
    have = {r["name"] for r in conn.execute("PRAGMA table_info(backlog_windows)")}
    if "source" in have:
        return
    conn.execute("ALTER TABLE backlog_windows RENAME TO backlog_windows_v5")
    conn.executescript(new_windows_sql())
    conn.execute(f"INSERT INTO backlog_windows ({_WINDOW_COLUMNS}, source) "
                 f"SELECT {_WINDOW_COLUMNS}, 'alerts' FROM backlog_windows_v5")
    conn.execute("DROP TABLE backlog_windows_v5")


def _to_v7(conn: sqlite3.Connection) -> None:
    """Schema 7: `fits` is created by SCHEMA and `bars.base_version` added on open; no stored row changes."""


def _to_v8(conn: sqlite3.Connection) -> None:
    """Schema 8: `s2_ids` is created by SCHEMA on open; no stored row changes."""


def _to_v9(conn: sqlite3.Connection) -> None:
    """Schema 9: `findpapers_seeds` is created by SCHEMA on open; no stored row changes."""


def _to_v10(conn: sqlite3.Connection) -> None:
    """Schema 10: `triage_batches.alias_map`, the ids a Message Batch's
    candidates were sent under. A batch from before it keeps NULL and is read with its real ids, as it was sent."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'triage_batches'").fetchone():
        have = {r["name"] for r in conn.execute("PRAGMA table_info(triage_batches)")}
        if "alias_map" not in have:
            conn.execute("ALTER TABLE triage_batches ADD COLUMN alias_map TEXT")


def _to_v11(conn: sqlite3.Connection) -> None:
    """Schema 11: the resolver's `alert_listings.match_note` and `resolved_from`, added by ADDED on open; a listing
    matched before keeps NULL in both, which is how the rematch and the title copy tell it from a resolved one."""


def new_windows_sql() -> str:
    """The `backlog_windows` statement of SCHEMA."""
    start = SCHEMA.index("CREATE TABLE IF NOT EXISTS backlog_windows")
    return SCHEMA[start:SCHEMA.index(");", start) + 2]


def _to_v12(conn: sqlite3.Connection) -> None:
    """Schema 12: `candidates.retracted`, `published_checked_at` and `published_source`, and the alert listings'
    `confidence`, added by ADDED on open; a row stored before keeps NULL in each (unknown, never looked up, not
    rated: `alerts confidence --fill` rates the stored matches)."""


def _to_v13(conn: sqlite3.Connection) -> None:
    """Schema 13: hold the papers only the old look-back pulled in, once, and say how many."""
    from .lookback import hold_lookback, migration_line
    set_cutover(conn)
    _tell(migration_line(conn, hold_lookback(conn, _now())))


def _to_v14(conn: sqlite3.Connection) -> None:
    """Schema 14: papers judged `not` under paper-triage 0.3.0 that have no DOI but another identifier were sent
    to triage flagged as having none, which the skill always judges `not`. Their rows move to
    `triage_superseded`, so each is due once more; this step runs once, so a second `not` stands."""
    from .cuts import lacking_identifier
    have = {r[1] for r in conn.execute("PRAGMA table_info(triage)")}
    if "skill_version" not in have:
        return
    rows = conn.execute("SELECT t.cand_id FROM triage t JOIN candidates c USING (cand_id) "
                        "WHERE t.skill_version = '0.3.0' AND t.verdict = 'not' AND (c.doi IS NULL OR c.doi = '')")
    no_doi = {int(r[0]) for r in rows}
    ids = sorted(no_doi - lacking_identifier(conn, no_doi, library=True))
    if not ids:
        return
    conn.execute("CREATE TABLE IF NOT EXISTS triage_superseded AS SELECT * FROM triage WHERE 0")
    marks = ", ".join("?" * len(ids))
    conn.execute(f"INSERT INTO triage_superseded SELECT * FROM triage WHERE skill_version = '0.3.0' "
                 f"AND verdict = 'not' AND cand_id IN ({marks})", ids)
    conn.execute(f"DELETE FROM triage WHERE skill_version = '0.3.0' AND verdict = 'not' AND cand_id IN ({marks})",
                 ids)
    _tell(f"Discovery store: {len(ids)} papers judged not for lacking an identifier they have are due for "
          "triage once more")


def _to_v15(conn: sqlite3.Connection) -> None:
    """Schema 15: rows a merge left on a merged-away candidate go (merge.py), once, and say how many."""
    dropped = drop_left_behind(conn)
    if dropped:
        _tell(f"Discovery store: {dropped} rows of merged-away papers removed (holds, Zotero adds, explore "
              "memberships)")


def _to_v16(conn: sqlite3.Connection) -> None:
    """Schema 16: the 10.1101 preprint flags under the rule that reads bioRxiv's DOI shape when no Crossref type is
    known, once, and say how many changed."""
    changed = recompute_rxiv_flags(conn)
    if changed:
        _tell(f"Discovery store: {changed} preprint flags of 10.1101 papers recomputed")


def _to_v17(conn: sqlite3.Connection) -> None:
    """Schema 17: `rank_unscored` is created by SCHEMA on open; no stored row changes."""


def _to_v18(conn: sqlite3.Connection) -> None:
    """Schema 18: `candidates.slimmed_at` and `alert_messages.raw_removed_at` are ADDED columns, added on open; no
    stored row changes."""


def recompute_rxiv_flags(conn: sqlite3.Connection) -> int:
    """Sets `is_preprint` on every 10.1101 candidate from its stored type and DOI shape; returns how many changed.
    No commit."""
    from .worktypes import rxiv_shaped
    updates = []
    for r in conn.execute("SELECT cand_id, doi, work_type, is_preprint FROM candidates WHERE doi LIKE '10.1101/%'"):
        new = int(rxiv_shaped(r["doi"]) or (r["work_type"] or "").lower() in ("posted-content", "preprint"))
        if r["is_preprint"] is None and not new:
            continue                    # never flagged and not a preprint: nothing to correct
        if r["is_preprint"] != new:
            updates.append((new, int(r["cand_id"])))
    conn.executemany("UPDATE candidates SET is_preprint = ? WHERE cand_id = ?", updates)
    return len(updates)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _tell(text: str) -> None:
    """A line from a migration: through the run's console when there is one, else standard error (so a command
    whose standard output is JSON stays parseable)."""
    from ..console import current
    con = current()
    if con is not None:
        con.line(text)
    else:
        sys.stderr.write(text + "\n")


def set_cutover(conn: sqlite3.Connection, when: Optional[str] = None) -> None:
    """Records the dry-run cutover, and when identifiers other than the DOI started being kept, once each; a
    later call leaves them as they are."""
    for key in (DRY_RUN_CUTOVER, IDENTIFIERS_FROM):
        conn.execute("INSERT OR IGNORE INTO store_state (key, value) VALUES (?, ?)", (key, when or _now()))


def set_state(conn: sqlite3.Connection, key: str, value: str) -> None:
    """Sets one store_state value, replacing any earlier one. No commit."""
    conn.execute("INSERT OR REPLACE INTO store_state (key, value) VALUES (?, ?)", (key, value))


def state_value(conn: sqlite3.Connection, key: str) -> Optional[str]:
    try:
        row = conn.execute("SELECT value FROM store_state WHERE key = ?", (key,)).fetchone()
    except sqlite3.OperationalError:
        return None     # a store from before the table, opened read-only
    return None if row is None else str(row[0])


# user_version a step upgrades from -> the step. A new store skips them all (nothing to upgrade).
MIGRATIONS = {1: _to_v2, 2: _to_v3, 3: _to_v4, 4: _to_v5, 5: _to_v6, 6: _to_v7, 7: _to_v8, 8: _to_v9, 9: _to_v10,
              10: _to_v11, 11: _to_v12, 12: _to_v13, 13: _to_v14, 14: _to_v15, 15: _to_v16,
              16: _to_v17, 17: _to_v18}


def open_store(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    # WAL lets readers go on while one process writes, and writers queue on the busy timeout. It persists in
    # the file; set on every read-write open (the first one converts the store), never on a read-only one.
    conn.execute("PRAGMA journal_mode=WAL")
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    conn.executescript(SCHEMA)
    for table, cols in ADDED.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, kind in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {kind}")
    for step in range(version or SCHEMA_VERSION, SCHEMA_VERSION):
        MIGRATIONS[step](conn)
    set_cutover(conn)       # a new store: no dry run before it, so every dry run comes after the cutover
    conn.execute("CREATE INDEX IF NOT EXISTS candidates_title_key ON candidates (title_key)")
    # Never lower: an older zotwise still running after an update (an app server, a scheduled run) may open a
    # store a newer one has moved on; its own steps are already done there, and stamping the number back would
    # make the store read as not yet upgraded.
    conn.execute(f"PRAGMA user_version = {max(version, SCHEMA_VERSION)}")
    conn.commit()
    return conn


def open_store_readonly(path: Path) -> Optional[sqlite3.Connection]:
    """For status and dry runs: None when no store exists; never creates one."""
    if not path.exists():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_S)
    conn.row_factory = sqlite3.Row
    _as_upgraded(conn)
    return conn


def _as_upgraded(conn: sqlite3.Connection) -> None:
    """Reads a store an older zotwise left, before a read-write open has added the newer ADDED columns, as it will
    read once they are there (NULL on every row): a temporary view of the same name shadows each table that lacks
    one, so the status and dry runs need no fallback of their own. The views live in the connection's own temp
    schema and go with it; the store stays read-only and untouched."""
    for table, cols in ADDED.items():
        try:
            have = {r[1] for r in conn.execute(f"PRAGMA main.table_info({table})")}
        except sqlite3.DatabaseError:
            return          # not a store we can read; the caller's own query says so
        missing = [c for c in cols if have and c not in have]
        if missing:
            extra = ", ".join(f"NULL AS {c}" for c in missing)
            conn.execute(f"CREATE TEMP VIEW {table} AS SELECT *, {extra} FROM main.{table}")


@dataclass(frozen=True)
class Candidate:
    """One sighting's view of a paper, as a feed reports it."""

    title: str
    doi: Optional[str] = None
    openalex_id: Optional[str] = None
    abstract: Optional[str] = None
    abstract_source: Optional[str] = None
    venue: Optional[str] = None
    issns: Tuple[str, ...] = ()
    year: Optional[int] = None
    pub_date: Optional[str] = None
    authors: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)
    work_type: Optional[str] = None
    is_preprint: Optional[bool] = None
    # Short OpenAlex IDs of the works it cites, when the feed asked OpenAlex for them; None when not asked.
    referenced_works: Optional[Tuple[str, ...]] = None
    # Short OpenAlex ID of its primary topic (T1234), when the feed asked OpenAlex for it.
    primary_topic: Optional[str] = None
    # OpenAlex `language` (ISO 639-1, lower case), when the feed asked OpenAlex for it.
    language: Optional[str] = None
    # The preprint this published version replaced (alert listings), so the two are one candidate.
    preprint_doi: Optional[str] = None
    # 0 not retracted, 1 retracted, 2 withdrawn, when the source says; None when it does not.
    retracted: Optional[int] = None
    # Identifiers other than the DOI, when the source gives them (the no_identifier cut): an arXiv ID
    # (2401.01234), a PubMed ID, a PMC ID (PMC123) and an ISBN.
    arxiv_id: Optional[str] = None
    pmid: Optional[str] = None
    pmcid: Optional[str] = None
    isbn: Optional[str] = None


# INDEXED BY: without statistics SQLite may pick the DOI index for `doi IS NULL`, which would walk every
# DOI-less row (most of an alert backlog) on each merge.
BY_KEY = "SELECT * FROM candidates INDEXED BY candidates_title_key WHERE title_key = ? ORDER BY cand_id LIMIT 1"
BY_KEY_WITHOUT_DOI = ("SELECT * FROM candidates INDEXED BY candidates_title_key WHERE title_key = ? AND doi IS NULL "
                      "ORDER BY cand_id LIMIT 1")


def _find(conn: sqlite3.Connection, doi: Optional[str], key: Optional[str]) -> Optional[sqlite3.Row]:
    if doi:
        row = conn.execute("SELECT * FROM candidates WHERE doi = ?", (doi,)).fetchone()
        if row is not None:
            return row
    if key is None:
        return None
    # Title plus author, through the indexed column: only a row without a DOI merges with one that has a
    # DOI, and a candidate without a DOI merges with any row (the first stored, for a stable answer).
    return conn.execute(BY_KEY_WITHOUT_DOI if doi else BY_KEY, (key,)).fetchone()


def upsert(conn: sqlite3.Connection, cand: Candidate, feed: str, detail: str, run_id: str,
           now: datetime, library_ids: AbstractSet[str] = frozenset(), weekly: bool = False,
           moved: Optional[Counter] = None, commit: bool = True, sighting: bool = True) -> int:
    """Insert the candidate or merge it into the row it matches, and record the sighting. Returns cand_id.

    A merge fills fields the stored row lacks and never overwrites one it has (the first good value
    stays); `last_seen` moves on. A sighting already recorded for (candidate, feed, detail) is kept as is,
    except that a weekly sighting (`weekly`) takes over one from a backlog or backfill run: its `run_id`
    becomes this run's and its `first_seen` stays. Never the reverse.
    A candidate that carries its referenced works (an OpenAlex feed) needs no enrichment: `library_cites`
    counts those that are in `library_ids` (the library's OpenAlex IDs) and `enriched_at` is set.
    A published version that carries its preprint's DOI takes the preprint's candidate into itself (merge.py),
    counted in `moved`. `commit=False` leaves the transaction open for a caller that commits once at its end.
    `sighting=False` stores the candidate with no sighting of its own (a published version found for a stored
    preprint: the preprint's sightings move to it).
    A seen record (`slimmed_at` set) only moves `last_seen` and gains the sighting: no field is filled, no
    enrichment is recorded, nothing is raised.
    """
    doi = normalize_doi(cand.doi)
    key = title_key(cand.title, _surname(list(cand.authors)))
    stamp = now.isoformat()
    incoming: Dict[str, Any] = {
        "doi": doi, "openalex_id": cand.openalex_id, "title": cand.title or None,
        "abstract": cand.abstract or None, "abstract_source": cand.abstract_source if cand.abstract else None,
        "venue": cand.venue, "issns": json.dumps(list(cand.issns)) if cand.issns else None, "year": cand.year,
        "pub_date": cand.pub_date, "authors": json.dumps(list(cand.authors)) if cand.authors else None,
        "work_type": cand.work_type, "is_preprint": None if cand.is_preprint is None else int(cand.is_preprint),
        "library_cites": None, "enriched_at": None, "primary_topic_id": cand.primary_topic,
        "language": cand.language, "preprint_doi": normalize_doi(cand.preprint_doi), "retracted": cand.retracted,
        "arxiv_id": cand.arxiv_id, "pmid": cand.pmid, "pmcid": cand.pmcid, "isbn": cand.isbn}
    if cand.referenced_works is not None:
        incoming["library_cites"] = sum(1 for w in set(cand.referenced_works) if w in library_ids)
        incoming["enriched_at"] = stamp
    row = _find(conn, doi, key)
    if row is None:
        values = {**incoming, "title_only": _title_only(incoming["abstract"], incoming["abstract_source"]),
                  "first_seen": stamp, "last_seen": stamp,
                  "in_library": 0, "title_key": key}
        cols = list(values)
        cur = conn.execute(f"INSERT INTO candidates ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                           [values[c] for c in cols])
        # An INSERT into a rowid table always sets lastrowid; it is None only before any insert.
        assert cur.lastrowid is not None
        cand_id = int(cur.lastrowid)
    elif row["slimmed_at"] is not None:
        # A seen record only learns that it was seen again: filling its dropped fields back from whatever feed
        # returned it would make it half a record that every reader then skips anyway, and would cost the space
        # the tidy freed. A new weekly Scholar Alert brings its full record back through OpenAlex instead
        # (enrich.restore_seen).
        cand_id = int(row["cand_id"])
        conn.execute("UPDATE candidates SET last_seen = ? WHERE cand_id = ?", (stamp, cand_id))
    else:
        cand_id = int(row["cand_id"])
        fill = {c: v for c, v in incoming.items() if v is not None and row[c] is None}
        if cand.retracted is not None and row["retracted"] is not None and cand.retracted > row["retracted"]:
            # The flag only goes up: a later sighting saying 0 never clears a retraction, but a retraction found
            # after a first "not retracted" is taken.
            fill["retracted"] = cand.retracted
        if (row["abstract_source"] == ALERT_SNIPPET and incoming["abstract"]
                and incoming["abstract_source"] != ALERT_SNIPPET):
            # A real abstract from any other source replaces a stored snippet (never the reverse).
            fill["abstract"], fill["abstract_source"] = incoming["abstract"], incoming["abstract_source"]
        if "abstract" not in fill:
            fill.pop("abstract_source", None)   # the source goes with the abstract it describes
        fill["last_seen"] = stamp
        abstract = fill.get("abstract") or row["abstract"]
        source = fill.get("abstract_source") if "abstract" in fill else row["abstract_source"]
        fill["title_only"] = _title_only(abstract, source)
        if row["title_key"] is None:
            # A row stored without a title or authors gets its key once a sighting supplies them.
            authors = json.loads(fill.get("authors") or row["authors"] or "[]")
            fill["title_key"] = title_key(fill.get("title") or row["title"], _surname(authors))
        conn.execute(f"UPDATE candidates SET {', '.join(f'{c} = ?' for c in fill)} WHERE cand_id = ?",
                     [*fill.values(), cand_id])
    pre = incoming["preprint_doi"]
    if pre and pre != doi:
        old = conn.execute("SELECT cand_id FROM candidates WHERE doi = ?", (pre,)).fetchone()
        if old is not None and int(old[0]) != cand_id:
            merge_candidates(conn, int(old[0]), cand_id, moved if moved is not None else Counter(),
                             weekly=weekly and sighting)
    if sighting:
        conn.execute("INSERT OR IGNORE INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?,?,?,?,?)",
                     (cand_id, feed, detail, stamp, run_id))
    if weekly and sighting:
        # Without this a paper first sighted by a backfill would stay backfill-only (never scored or triaged
        # weekly) even after a weekly feed reports it under the same detail.
        kinds = ", ".join("?" * len(BACKLOG_KINDS))
        conn.execute(f"UPDATE sightings SET run_id = ? WHERE cand_id = ? AND feed = ? AND detail = ? AND run_id IN "
                     f"(SELECT run_id FROM runs WHERE kind IN ({kinds}))",
                     (run_id, cand_id, feed, detail, *BACKLOG_KINDS))
    if commit:
        conn.commit()
    return cand_id


def raise_retracted(conn: sqlite3.Connection, dois: Iterable[str], flag: int, commit: bool = True) -> int:
    """Raise `retracted` to `flag` on the stored candidates with these DOIs (never lowering it). Returns how many
    changed."""
    changed = 0
    for doi in {d for d in (normalize_doi(x) for x in dois) if d}:
        changed += conn.execute("UPDATE candidates SET retracted = ? WHERE doi = ? AND (retracted IS NULL OR "
                                "retracted < ?)", (flag, doi, flag)).rowcount
    if commit:
        conn.commit()
    return changed


def _title_only(abstract: Optional[str], source: Optional[str]) -> int:
    """1 without an abstract, and with only an alert snippet (scored on title-only vectors)."""
    return int(not abstract or source == ALERT_SNIPPET)


def library_keys(items: Iterable[Dict[str, Any]]) -> Tuple[set, set]:
    """The library's DOIs and title keys, from the Zotero inventory's item records."""
    dois, keys = set(), set()
    for item in items:
        doi = normalize_doi(item.get("doi"))
        if doi:
            dois.add(doi)
        key = title_key(item.get("title"), (item.get("first_author") or {}).get("last"))
        if key:
            keys.add(key)
    return dois, keys


def mark_in_library(conn: sqlite3.Connection, items: Iterable[Dict[str, Any]], commit: bool = True) -> int:
    """Set `in_library` on every candidate: its DOI is in the library, or failing that its normalised
    title plus first author surname matches a library item's, or its preprint's DOI is in the library (then
    `library_has_preprint` and the library item's title are set too, for the notes). Returns how many are in the
    library."""
    items = list(items)
    dois, keys = library_keys(items)
    titles = {normalize_doi(i.get("doi")): i.get("title") for i in items if normalize_doi(i.get("doi"))}
    marked = 0
    updates = []
    for row in conn.execute("SELECT cand_id, doi, title_key, preprint_doi, in_library, library_has_preprint, "
                            "library_preprint_title FROM candidates").fetchall():
        hit = bool(row["doi"] and row["doi"] in dois) or (row["title_key"] is not None and row["title_key"] in keys)
        # The library holds the preprint, not this published version: in the library all the same (not triaged
        # again), flagged so the notes say to swap the Zotero item by hand.
        has_preprint = not hit and bool(row["preprint_doi"] and row["preprint_doi"] in dois)
        title = titles.get(row["preprint_doi"]) if has_preprint else None
        marked += hit or has_preprint
        new = (int(hit or has_preprint), int(has_preprint), title)
        # Most rows keep their state from one call to the next; writing only the changed ones keeps a sync over
        # tens of thousands of candidates from rewriting every row.
        if new != (row["in_library"], row["library_has_preprint"], row["library_preprint_title"]):
            updates.append((*new, row["cand_id"]))
    conn.executemany("UPDATE candidates SET in_library = ?, library_has_preprint = ?, library_preprint_title = ? "
                     "WHERE cand_id = ?", updates)
    if commit:
        conn.commit()
    return marked


def candidate_count(conn: Optional[sqlite3.Connection]) -> int:
    if conn is None:
        return 0
    return int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])


def library_openalex_ids(conn: Optional[sqlite3.Connection], items: Iterable[Dict[str, Any]]) -> set:
    """Short OpenAlex IDs of the library's papers, from the library lookup; empty before one."""
    if conn is None:
        return set()
    # A Reference paper (reference.py) is never counted in `library_cites`.
    from .reference import learning
    dois = {d for d in (normalize_doi(i.get("doi")) for i in learning(items)) if d}
    try:
        rows = conn.execute("SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL").fetchall()
    except sqlite3.OperationalError:
        return set()   # a store from before the column existed, opened read-only
    return {r[1] for r in rows if r[0] in dois}


def not_weekly_sighted(conn: sqlite3.Connection) -> Set[int]:
    """Candidates with at least one sighting, every one of them from a backlog, backfill or explore run."""
    rows = conn.execute("SELECT g.cand_id FROM sightings g LEFT JOIN runs r ON r.run_id = g.run_id GROUP BY g.cand_id "
                        "HAVING SUM(COALESCE(r.kind, '') NOT IN " + _NOT_WEEKLY_KINDS + ") = 0")
    return {int(r[0]) for r in rows}


def explore_only(conn: sqlite3.Connection) -> Set[int]:
    """Candidates with at least one sighting, every one of them from an explore run: each explore run triages its
    own, so these are counted apart from the backlog and backfill ones."""
    rows = conn.execute("SELECT g.cand_id FROM sightings g LEFT JOIN runs r ON r.run_id = g.run_id GROUP BY g.cand_id "
                        "HAVING SUM(COALESCE(r.kind, '') <> 'explore') = 0")
    return {int(r[0]) for r in rows}


def backfill_only(conn: sqlite3.Connection) -> Set[int]:
    """Backlog-only candidates with at least one sighting from a backfill run."""
    rows = conn.execute("SELECT DISTINCT g.cand_id FROM sightings g JOIN runs r ON r.run_id = g.run_id "
                        "WHERE r.kind = 'backfill'")
    # Seen records are never ranked, triaged or counted by the backfill again.
    return ({int(r[0]) for r in rows} & not_weekly_sighted(conn)) - slimmed(conn)


def alert_backlog_only(conn: sqlite3.Connection) -> Set[int]:
    """Backlog-only candidates with at least one Scholar Alert sighting from a backlog run: what
    the backlog's own commands work on, so backfill candidates never enter alert work. A candidate seen by
    both is in both sets; whichever triage reaches it first judges it."""
    rows = conn.execute("SELECT DISTINCT g.cand_id FROM sightings g JOIN runs r ON r.run_id = g.run_id "
                        "WHERE r.kind = 'backlog' AND g.feed = 'scholar_alert'")
    # Seen records are never enriched, ranked, triaged or counted by the backlog again.
    return ({int(r[0]) for r in rows} & not_weekly_sighted(conn)) - slimmed(conn)


def slimmed(conn: sqlite3.Connection) -> Set[int]:
    """The seen records, for callers that work with id sets rather than SQL; empty on a store from before the
    column, opened read-only."""
    try:
        return {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE slimmed_at IS NOT NULL")}
    except sqlite3.OperationalError:
        return set()


def unsighted(conn: sqlite3.Connection) -> Set[int]:
    """Candidates with no sighting at all: retired when the only alerts that sighted them were rejected
    by the sender check; never scored, triaged or shown."""
    rows = conn.execute("SELECT cand_id FROM candidates c WHERE NOT EXISTS "
                        "(SELECT 1 FROM sightings g WHERE g.cand_id = c.cand_id)")
    return {int(r[0]) for r in rows}


def not_weekly(conn: sqlite3.Connection) -> Set[int]:
    """What the weekly run leaves alone: backlog-only and unsighted candidates."""
    return not_weekly_sighted(conn) | unsighted(conn)


def store_path(data_dir: Path) -> Path:
    return data_dir / "discovery" / STORE_NAME
