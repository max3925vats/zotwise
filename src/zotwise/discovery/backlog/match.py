"""`discovery backlog match` and `discovery backlog link`.

`match`: the alert matching over every listing with `match` NULL, from every account and any date (no `account`,
no `since`), newest alerts first, within the daily OpenAlex budget, resumable (`--limit N`). A title is looked up
once and a title matched before is copied. Then OpenAlex enrichment (abstracts, references, primary topic,
language) of the backlog-only candidates already linked, within the same budget; what it does not reach,
`backlog rank` enriches.

It takes the discovery lock and gives way to the scheduled runs:
matching goes in batches of MATCH_BATCH listings, and after each batch, and before enrichment, it checks whether
another process is waiting for the discovery lock (its `discovery.lock.wanted` file). If one is, it stops there,
naming the waiter, and releases the lock; each batch is committed as it goes, so running it again resumes. A library
lock holder no longer makes it give way.

`link`: one run of kind `backlog` (`backlog-<UTC stamp>`), then each listing of a `parsed` message whose message
no weekly run has sighted becomes a sighting, exactly as the weekly feed adds them (`listing_candidate`, feed
`scholar_alert`, detail the message's `msg_uid`), then `link_listings`. Only listings matching has reached
(`match` set: matched or `unmatched`) are linked; a listing still NULL waits for the next match, so it never turns
into a title-only twin of the candidate its DOI would have found. The same paper in many alerts or in both
accounts is one candidate with several sightings. Idempotent: a second link adds nothing.
"""

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

from ...config import Config
from ...lock import DISCOVERY, wanted_by
from ...net.http import JsonClient
from ..alerts.match import IGNORED, TitleRule
from ..alerts.confidence import tiers_text
from ..alerts.matching import KINDS, MatchReport, match_listings, more_clients
from ..cuts import alerts_feed_on, excluded
from ..enrich import EnrichStats, enrich
from ..feeds.scholar_alert import NAME as ALERT_FEED
from ..feeds.scholar_alert import link_listings, listing_candidate
from ..run import BACKLOG
from ..store import alert_backlog_only, library_openalex_ids, mark_in_library, upsert

# A message already sighted by a run of one of these kinds belongs to the weekly run.
WEEKLY_KINDS = ("run", "dry_run")
# Listings per batch: the most a scheduled run waits on the match (one batch's Crossref lookups, at most).
MATCH_BATCH = 200
COUNTS = (*KINDS, "copied", "requests", "listings", "swapped")


@dataclass
class MatchStep:
    match: MatchReport
    enrich: Optional[EnrichStats] = None
    enrich_note: str = ""
    gave_way: Optional[str] = None    # the lock holder it stopped for


def _batches(conn: sqlite3.Connection, cfg: Config, crossref: JsonClient, openalex: JsonClient,
             limit: Optional[int], step: MatchStep, live: bool) -> None:
    """Matching batch by batch into step.match, until nothing is left, the limit, a stop or a lock holder."""
    total, rule, failed = step.match, TitleRule.from_config(cfg), 0
    more = more_clients(cfg.alert_page_hosts, cfg.crossref_mailto) if live else None
    while limit is None or total.listings < limit:
        size = MATCH_BATCH if limit is None else min(MATCH_BATCH, limit - total.listings)
        r = match_listings(conn, crossref, openalex, size, rule=rule, offset=failed, more=more)
        for name in COUNTS:
            setattr(total, name, getattr(total, name) + getattr(r, name))
        for name in ("ranks", "notes", "services"):
            getattr(total, name).update(getattr(r, name))
        total.left, total.stopped = r.left, r.stopped
        # Listings a batch left NULL (a failed request) are skipped by the next batches, as one call would.
        failed += r.listings - r.resolved
        if r.stopped or r.listings < size:
            return
        step.gave_way = wanted_by(cfg.data_dir, DISCOVERY)
        if step.gave_way:
            return


def _latest_version(conn: sqlite3.Connection) -> Optional[str]:
    # The cold bar only: backlog and backfill keep the cold score, a learned row never counts.
    row = conn.execute("SELECT model_version FROM bars WHERE kind = 'cold' ORDER BY computed_at DESC LIMIT 1").fetchone()
    return str(row[0]) if row else None


def match_step(conn: sqlite3.Connection, cfg: Config, items: Sequence[Dict[str, Any]], crossref: JsonClient,
               openalex: JsonClient, limit: Optional[int], now: datetime, live: bool = True) -> MatchStep:
    """Matching, then enrichment of the backlog-only candidates already linked (module docstring). `live` gives
    the resolver its DataCite, Europe PMC, arXiv, bioRxiv and page clients (off in tests)."""
    step = MatchStep(MatchReport())
    _batches(conn, cfg, crossref, openalex, limit, step, live)
    if step.match.stopped:
        step.enrich_note = "enrichment not started: matching stopped first"
        return step
    step.gave_way = step.gave_way or wanted_by(cfg.data_dir, DISCOVERY)
    if step.gave_way:
        step.enrich_note = "enrichment not started: gave way to the lock holder"
        return step
    version = _latest_version(conn)
    if version is None:
        step.enrich_note = "enrichment waits for `backlog rank` (no bar computed yet)"
        return step
    ours = alert_backlog_only(conn)
    skip = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates")} - ours
    step.enrich = enrich(openalex, conn, version, library_openalex_ids(conn, items), now, skip)
    return step


@dataclass
class LinkReport:
    run_id: str = ""
    listings: int = 0                 # listings sighted under this run
    by_match: Dict[str, int] = field(default_factory=dict)
    waiting: int = 0                  # listings with match NULL, left for the next match
    ignored: int = 0                  # listings the resolver ignored (never candidates)
    weekly: int = 0                   # listings of messages a weekly run already sighted
    new: int = 0                      # candidates created
    merged: int = 0                   # sightings added to candidates that existed already
    in_library: int = 0               # backlog-only candidates already in the library
    cuts: Dict[str, int] = field(default_factory=dict)
    linked: int = 0                   # listings link_listings pointed at their candidate
    # Rows moved when a published version took its preprint's candidate in, per table.
    preprint_moves: Dict[str, int] = field(default_factory=dict)


def _weekly_messages(conn: sqlite3.Connection) -> set:
    rows = conn.execute("SELECT DISTINCT g.detail FROM sightings g JOIN runs r ON r.run_id = g.run_id "
                        "WHERE g.feed = ? AND r.kind IN (?, ?)", (ALERT_FEED, *WEEKLY_KINDS))
    return {str(r[0]) for r in rows}


def _sighted(conn: sqlite3.Connection) -> set:
    """(cand_id, msg_uid) pairs already sighted by the alerts feed under any run."""
    return {(int(r[0]), str(r[1])) for r in conn.execute(
        "SELECT cand_id, detail FROM sightings WHERE feed = ?", (ALERT_FEED,))}


def _due(conn: sqlite3.Connection) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT l.*, m.msg_uid AS message FROM alert_listings l JOIN alert_messages m USING (msg_uid) "
        "WHERE m.status = 'parsed' ORDER BY m.alert_date DESC, l.msg_uid, l.idx").fetchall()


def link_step(conn: sqlite3.Connection, cfg: Config, items: Sequence[Dict[str, Any]], now: datetime) -> LinkReport:
    """The backlog run's sightings (module docstring). Writes its `runs` row first, its counts at the end."""
    stamp = now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    report = LinkReport(run_id=f"backlog-{stamp}")
    conn.execute('INSERT OR REPLACE INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 (report.run_id, BACKLOG, now.isoformat(), None, "running", "{}"))
    weekly = _weekly_messages(conn)
    sighted = _sighted(conn)
    library_ids = library_openalex_ids(conn, items)
    before = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0])
    moves: Counter = Counter()
    for row in _due(conn):
        if row["message"] in weekly:
            report.weekly += 1
            continue
        if row["match"] is None:
            report.waiting += 1
            continue
        if row["match"] == IGNORED:
            report.ignored += 1          # a patent, talk, thesis ...: never a candidate
            continue
        if row["cand_id"] is not None and (int(row["cand_id"]), row["message"]) in sighted:
            continue                       # linked and sighted by an earlier backlog run
        cand_id = upsert(conn, listing_candidate(row), ALERT_FEED, row["message"], report.run_id, now, library_ids,
                         moved=moves)
        if (cand_id, row["message"]) in sighted:
            continue
        sighted.add((cand_id, row["message"]))
        conn.execute("UPDATE alert_listings SET cand_id = ? WHERE msg_uid = ? AND idx = ?",
                     (cand_id, row["msg_uid"], row["idx"]))
        report.listings += 1
        report.by_match[row["match"]] = report.by_match.get(row["match"], 0) + 1
    conn.commit()
    report.new = int(conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]) - before
    report.preprint_moves = dict(moves)
    report.merged = report.listings - report.new
    report.linked = link_listings(conn)
    mark_in_library(conn, items)
    ours = alert_backlog_only(conn)
    report.in_library = sum(1 for (c,) in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 1")
                            if int(c) in ours)
    removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    report.cuts = {name: len(ids & ours) for name, ids in removal.removed.items()}
    counts = {k: v for k, v in vars(report).items() if k != "run_id"}
    conn.execute('UPDATE runs SET "end" = ?, outcome = ?, counts = ? WHERE run_id = ?',
                 (datetime.now(timezone.utc).isoformat(), "ok", json.dumps(counts), report.run_id))
    conn.commit()
    return report


def match_lines(step: MatchStep) -> List[str]:
    m = step.match
    kinds = ", ".join(f"{k} {getattr(m, k)}" for k in KINDS)
    kinds += "; " + tiers_text(m.tiers)
    lines = [f"backlog match: {kinds}, title copied {m.copied}, preprints swapped {m.swapped}; requests "
             f"{m.requests}; still to match {m.left}"]
    if m.stopped:
        lines.append(f"Stopped: {m.stopped}; the rest is matched next time")
    if step.enrich is not None:
        e = step.enrich
        lines.append(f"Enrichment of linked backlog candidates: due {e.due}, enriched {e.enriched}, abstracts gained "
                     f"{e.abstracts_gained}, unknown {e.unknown}, failed {e.failed}")
    elif step.enrich_note:
        lines.append(f"Enrichment: {step.enrich_note}")
    return lines


def link_lines(r: LinkReport) -> List[str]:
    kinds = ", ".join(f"{k} {r.by_match.get(k, 0)}" for k in KINDS if k != IGNORED)
    lines = [f"backlog link (run {r.run_id}): {r.listings} listings sighted ({kinds}); ignored {r.ignored}; still to "
             f"match {r.waiting}; already sighted by a weekly run {r.weekly}",
             f"Candidates: new {r.new}, merged with existing {r.merged}, backlog-only already in the library "
             f"{r.in_library}"]
    if r.cuts:
        lines.append("Removed by the cuts that are on: " + ", ".join(f"{k} {v}" for k, v in sorted(r.cuts.items())))
    if r.preprint_moves:
        lines.append("Preprints merged into their published version: " + ", ".join(
            f"{k} {v}" for k, v in sorted(r.preprint_moves.items())))
    return lines


__all__ = ["LinkReport", "MatchStep", "link_lines", "link_step", "match_lines", "match_step"]
