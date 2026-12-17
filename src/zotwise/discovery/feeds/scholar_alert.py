"""The `scholar_alert` feed: the weekly alerts account, through the raw cache.

Inside the feed: fetch the window's new messages (read-only IMAP), parse new or outdated ones, match listings
with `match` NULL, then add one record per listing of a message in the window. A matched listing becomes its
OpenAlex or Crossref record; an unmatched one (or one matching could not reach yet) becomes a title-only
candidate with the snippet as stand-in abstract (`alert_snippet`). The sighting detail is the message's
`msg_uid`, so the same paper in two alerts is one candidate with two sightings.

Every listing sighted is linked to its candidate after the run stores the records, a title-only one too (by its
title key). Listings from messages up to LATE_DAYS before the window that were matched after their run (matching
stopped on a budget or a block) are added too when they are not linked yet, or are linked to a candidate with no
DOI while the match has one: the sighting again gives that candidate its DOI, so a late match is not lost. Older
messages (a backlog cached with `alerts fetch --since`) are never matched or sighted here: they belong to the
backlog, which keeps its ranked order instead of skipping the bar.

The window is the run's (it already carries the overlap); the cache makes the overlap free.
"""

import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable, List, Optional, Tuple

from ...config import account_tag
from ..alerts.confidence import tiers_text
from ..alerts.imap import fetch
from ..alerts.match import IGNORED, MATCHED_KINDS, TitleRule, candidate_from_json
from ..alerts.matching import MoreClients, match_listings
from ..alerts.parse import parse_cached, split_author_line
from ..store import ALERT_SNIPPET, BY_KEY, DUE_RUN, Candidate, title_key
from .common import Clients, FeedResult, Window

NAME = "scholar_alert"
LATE_DAYS = 28
OFF_LINE = "scholar_alert: off, scholar_imap_user not set"

# A seen record (a below-bar paper the store slimmed) that a new weekly alert sights is due as any alert paper is:
# an alert is the reader being told about this paper now, which weighs more than an old score's judgement. So it
# gets its full record back and is scored again before triage. False lets the seen mark win instead: the alert then
# only adds its sighting, as any other feed's does.
ALERT_BRINGS_BACK_SEEN = True


@dataclass(frozen=True)
class AlertSource:
    """Where the feed reads: the data folder (cache), the weekly account, and injectable IMAP access."""

    data_dir: Path
    user: str = field(repr=False)
    connect: Optional[Callable[[], Any]] = None
    password_reader: Optional[Callable[[str], str]] = None     # None: the Keychain
    host: str = "imap.gmail.com"                               # [scholar_imap_hosts], Gmail when unnamed
    mailboxes: Tuple[str, ...] = ()                            # [scholar_imap_mailboxes]
    rule: TitleRule = TitleRule()                              # the Crossref title match's cut-offs
    more: Optional[MoreClients] = None                         # the resolver's other services; None: off


@dataclass
class AlertStats:
    messages: int = 0
    unparsed: int = 0
    listings: int = 0
    doi_in_url: int = 0
    crossref: int = 0
    unmatched: int = 0
    other: int = 0          # id_converted and page
    ignored: int = 0
    notes: List[str] = field(default_factory=list)
    tiers: Counter = field(default_factory=Counter)     # this window's listings per confidence tier
    sighted: List[Tuple[str, int]] = field(default_factory=list)    # (msg_uid, idx) of every listing sighted

    def line(self) -> str:
        return (f"Scholar Alerts: {self.messages} messages ({self.unparsed} unparsed), {self.listings} listings, "
                f"matched doi_in_url {self.doi_in_url}, other identifiers {self.other}, crossref {self.crossref}, "
                f"unmatched {self.unmatched}, ignored {self.ignored}; {tiers_text(self.tiers)}")


def listing_candidate(row: sqlite3.Row) -> Candidate:
    """The candidate a listing stands for: its matched record, else title, first author, year, venue, snippet."""
    if row["match"] in MATCHED_KINDS and row["record"]:
        return candidate_from_json(row["record"])
    line = split_author_line(row["raw_authors_venue"] or "")
    authors = ({"family": line.first_surname, "given": line.first_initials},) if line.first_surname else ()
    snippet = (row["raw_snippet"] or "").strip() or None
    return Candidate(title=row["raw_title"], authors=authors, year=line.year, venue=line.venue, abstract=snippet,
                     abstract_source=ALERT_SNIPPET if snippet else None)


def _floor(window: Window) -> date:
    """The earliest message date the weekly feed matches or sights."""
    return window.start - timedelta(days=LATE_DAYS)


def _rows(conn: sqlite3.Connection, tag: str, window: Window) -> List[sqlite3.Row]:
    return conn.execute(
        "SELECT l.*, m.msg_uid AS message FROM alert_listings l JOIN alert_messages m USING (msg_uid) "
        "WHERE m.account = ? AND m.status = 'parsed' AND ("
        "(substr(m.alert_date, 1, 10) BETWEEN ? AND ?) "
        "OR (substr(m.alert_date, 1, 10) BETWEEN ? AND ? AND l.match IS NOT NULL AND (l.cand_id IS NULL "
        "OR (l.doi IS NOT NULL AND EXISTS (SELECT 1 FROM candidates c WHERE c.cand_id = l.cand_id "
        "AND c.doi IS NULL))))) "
        "ORDER BY m.alert_date, l.msg_uid, l.idx",
        (tag, window.start.isoformat(), window.end.isoformat(), _floor(window).isoformat(),
         (window.start - timedelta(days=1)).isoformat())).fetchall()


def scholar_alert_feed(window: Window, clients: Clients, conn: sqlite3.Connection, source: AlertSource,
                       now: datetime, result: FeedResult, stats: AlertStats) -> None:
    """Fills `result`; AlertAccessError and NetworkError propagate to the runner (the feed fails alone)."""
    tag = account_tag(source.user)
    fetched = fetch(conn, source.data_dir, source.user, window.start, window.end, now, source.connect,
                    source.password_reader, host=source.host, mailboxes=source.mailboxes)
    stats.notes.extend(f"scholar_alert: {w}" for w in fetched.warnings)
    parse_cached(conn, source.data_dir, now)
    matched = match_listings(conn, clients.crossref, clients.openalex, account=tag, since=_floor(window),
                             rule=source.rule, more=source.more)
    result.requests += matched.requests
    if matched.stopped:
        stats.notes.append(f"scholar_alert: matching stopped, the rest next run: {matched.stopped}")
    stats.messages, stats.unparsed = (int(x or 0) for x in conn.execute(
        "SELECT COUNT(*), SUM(status = 'unparsed') FROM alert_messages WHERE account = ? "
        "AND substr(alert_date, 1, 10) BETWEEN ? AND ?",
        (tag, window.start.isoformat(), window.end.isoformat())).fetchone())
    for row in _rows(conn, tag, window):
        stats.listings += 1
        kind = row["match"]
        if row["confidence"]:
            stats.tiers[row["confidence"]] += 1
        if kind == IGNORED:
            stats.ignored += 1           # a patent, talk, thesis ...: never a candidate
            continue
        if kind in ("doi_in_url", "crossref"):
            setattr(stats, kind, getattr(stats, kind) + 1)
        elif kind in MATCHED_KINDS:
            stats.other += 1
        else:
            stats.unmatched += 1
        # Appended past FeedResult.add's DOI dedup: one sighting per alert message.
        result.records.append((listing_candidate(row), row["message"]))
        stats.sighted.append((row["msg_uid"], int(row["idx"])))


def link_listings(conn: sqlite3.Connection, sighted: Iterable[Tuple[str, int]] = (), commit: bool = True) -> int:
    """Every listing with `cand_id` NULL and `match` set (never `ignored`) gets the candidate with its DOI, else
    its title key; so does every listing in `sighted` that matching has not reached (`match` NULL), since its
    title-only candidate was just stored. A listing linked to a candidate with no DOI whose match now has one is
    pointed at the candidate holding that DOI, when there is one."""
    linked = 0
    rows = conn.execute("SELECT * FROM alert_listings WHERE cand_id IS NULL AND match IS NOT NULL "
                        "AND match != ?", (IGNORED,)).fetchall()
    for uid, idx in sighted:
        rows += conn.execute("SELECT * FROM alert_listings WHERE msg_uid = ? AND idx = ? AND cand_id IS NULL "
                             "AND match IS NULL", (uid, idx)).fetchall()
    for row in rows:
        hit = None
        if row["doi"]:
            hit = conn.execute("SELECT cand_id FROM candidates WHERE doi = ?", (row["doi"],)).fetchone()
        if hit is None:
            cand = listing_candidate(row)
            key = title_key(cand.title, (cand.authors[0].get("family") if cand.authors else None))
            hit = conn.execute(BY_KEY, (key,)).fetchone() if key else None
        if hit is not None:
            conn.execute("UPDATE alert_listings SET cand_id = ? WHERE msg_uid = ? AND idx = ?",
                         (int(hit[0]), row["msg_uid"], row["idx"]))
            linked += 1
    # A late match whose DOI went to another candidate (its record's title key differs from the alert's).
    for row in conn.execute("SELECT l.msg_uid, l.idx, d.cand_id AS to_id FROM alert_listings l "
                            "JOIN candidates c ON c.cand_id = l.cand_id JOIN candidates d ON d.doi = l.doi "
                            "WHERE l.doi IS NOT NULL AND c.doi IS NULL AND d.cand_id != l.cand_id").fetchall():
        conn.execute("UPDATE alert_listings SET cand_id = ? WHERE msg_uid = ? AND idx = ?",
                     (int(row["to_id"]), row["msg_uid"], row["idx"]))
        linked += 1
    if commit:
        conn.commit()
    return linked


def seen_to_bring_back(conn: sqlite3.Connection) -> List[int]:
    """Seen records outside the library with a weekly alert sighting newer than their slimming, from a run whose
    sightings make a paper due (a backlog alert never brings one back); empty when ALERT_BRINGS_BACK_SEEN is off."""
    if not ALERT_BRINGS_BACK_SEEN:
        return []
    rows = conn.execute(
        "SELECT c.cand_id FROM candidates c WHERE c.slimmed_at IS NOT NULL AND c.in_library = 0 AND EXISTS "
        "(SELECT 1 FROM sightings g JOIN runs r ON r.run_id = g.run_id WHERE g.cand_id = c.cand_id "
        f"AND g.feed = '{NAME}' AND {DUE_RUN} AND julianday(g.first_seen) > julianday(c.slimmed_at)) "
        "ORDER BY c.cand_id").fetchall()
    return [int(r[0]) for r in rows]
