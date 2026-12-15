"""The staged cuts: which stored candidates each cut removes.

Each cut is built off and changes behaviour only when named in `discovery_cuts`. Here, for the seven that
remove candidates by what is stored about them:

- `types`: a candidate of a work type discovery does not keep (worktypes.kept_type).
- `retired`: a candidate whose every sighting comes from a source no longer followed: a topic not on the
  current topic list, a journal disabled or gone from the watchlist, an author unconfirmed or gone, a query
  gone. Computed from the current lists every time, never stored, so a later sighting from a followed
  source brings the candidate back. Feeds without a list (preprint, and feeds not built yet) are always
  followed, and while no topic list is stored every topic is.
  A topic in `topic_exclude` is never followed; `Removal.by_exclusion` holds the candidates
  retired only because of it.
- `primary_topic`: a candidate seen only by the topic feed whose stored primary topic is not on the topic
  list. One whose primary topic is not known yet is not removed; it is counted as unknown.
- `language`: a candidate whose stored OpenAlex language is set and is not `en`. One with no language
  recorded is kept, so a missing field never drops a paper. A candidate's language is often learnt only at
  enrichment, so the cut takes it out of scoring and triage from then on.
- `notices`: a candidate that is not a paper (notpaper.not_a_paper): a notice (a correction, retraction or
  expression of concern), journal paratext (a cover, a contents list, an editorial board), or a type not kept.
  Sources type many of these as articles, so the `types` cut misses them. `Removal.reasons` holds each one's
  reason, for the cut report.
- `retracted`: a candidate whose stored `retracted` flag is 1 (retracted) or 2 (withdrawn), as a feed or
  enrichment reported it. The feeds never filter retracted papers out at the source, so this cut's report shows
  what it would remove before it is turned on.

- `no_identifier`: a candidate with nothing to find it by again: no DOI (an arXiv paper's DataCite DOI counts),
  arXiv ID, PubMed or PMC ID or ISBN, read from the candidate and from the target links of the alert listings
  matched to it (a Google Books link counts as an ISBN, a pubmed, PMC or arxiv.org link as that ID, a DOI in a
  link as a DOI). A handle is not an identifier here. Computed every time, so a later sighting that brings an
  identifier keeps the paper.

The other cut, `centered`, removes nothing by itself; what it removes (candidates above the current bar that
fall below the centered one) needs vectors and is centered_effect's, in cutreport.py.

Only candidates not in the library are ever counted. A removed candidate is not enriched, scored or triaged.
"""

import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, AbstractSet, Dict, FrozenSet, Iterable, List, Optional, Set, Tuple

from ..config import DISCOVERY_CUTS
from .alerts.urlforms import DOI, PMCID, PMID, PREPRINTS, RS, leads
from .lists import ListError, Lists, lists_dir, load_lists
from .topics import followed_ids, latest_topic_list
from .notpaper import not_a_paper
from .worktypes import kept_type

TYPES, RETIRED, PRIMARY_TOPIC, CENTERED, LANGUAGE, NOTICES, RETRACTED, NO_IDENTIFIER = DISCOVERY_CUTS
# The cuts decided from stored fields alone.
BY_STORED = (TYPES, RETIRED, PRIMARY_TOPIC, LANGUAGE, NOTICES, RETRACTED, NO_IDENTIFIER)
ID_COLUMNS = ("arxiv_id", "pmid", "pmcid", "isbn")
# Alert link leads that are an identifier the cut accepts: DOIs (printed or converted) and PubMed and PMC IDs.
# An Elsevier PII or a Europe PMC preprint ID is not on the list.
ID_LEADS = frozenset({DOI, PMID, PMCID, RS, PREPRINTS})
ENGLISH = "en"
ALWAYS_FOLLOWED = None                          # a feed with no list to fall off


@dataclass(frozen=True)
class Followed:
    """The sources the current lists follow, per feed; a feed not named here is always followed."""

    journal_issns: FrozenSet[str]
    authors: FrozenSet[str]
    queries: FrozenSet[str]
    topics: Optional[FrozenSet[str]]     # None while no topic list is stored
    alerts_on: bool = True               # a scholar_alert sighting is followed while the feed is on

    def follows(self, feed: str, detail: str) -> bool:
        if feed == "journal":
            return detail in self.journal_issns
        if feed == "author":
            return detail in self.authors
        if feed == "europepmc":
            return detail in self.queries
        if feed == "topic":
            # An empty detail: none of the work's listed topics was in its batch, so no topic to retire it by.
            return self.topics is None or not detail or detail in self.topics
        if feed == "scholar_alert":
            return self.alerts_on
        return True


def followed_sources(lists: Lists, topic_ids: Optional[Iterable[str]], alerts_on: bool = True) -> Followed:
    """From the loaded lists (only enabled journals and confirmed authors) and the topic list's kept IDs.
    A journal sighting names the journal's first ISSN; any of its ISSNs counts, so reordering them in the
    watchlist retires nothing."""
    return Followed(frozenset(i for j in lists.journals for i in j.issns), frozenset(a.name for a in lists.authors),
                    frozenset(q.name for q in lists.queries), None if topic_ids is None else frozenset(topic_ids),
                    alerts_on)


def kept_topics(conn: sqlite3.Connection, exclude: AbstractSet[str] = frozenset()) -> Optional[List[str]]:
    """The followed topic IDs (kept and not excluded); None while no topic list is stored."""
    latest = latest_topic_list(conn)
    return None if latest is None else followed_ids(latest.topics, exclude)


@dataclass
class Removal:
    """Per cut asked for, the candidates it removes; candidates `primary_topic` could not judge; notes."""

    removed: Dict[str, Set[int]] = field(default_factory=dict)
    unknown_primary: Set[int] = field(default_factory=set)
    notes: List[str] = field(default_factory=list)
    by_exclusion: Set[int] = field(default_factory=set)    # retired only because a topic is in topic_exclude
    reasons: Dict[int, str] = field(default_factory=dict)  # the notices cut's reason per candidate it removes

    def union(self, names: Iterable[str]) -> Set[int]:
        out: Set[int] = set()
        for name in names:
            out |= self.removed.get(name, set())
        return out


def _columns(conn: sqlite3.Connection) -> Set[str]:
    return {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}


def _candidates(conn: sqlite3.Connection) -> List[Tuple[int, Optional[str], Optional[str]]]:
    """(cand_id, work_type, primary topic) of every candidate not in the library."""
    if "primary_topic_id" not in _columns(conn):
        # A store from before the column existed, opened read-only: no primary topic is known.
        return [(int(r[0]), r[1], None)
                for r in conn.execute("SELECT cand_id, work_type FROM candidates WHERE in_library = 0")]
    rows = conn.execute("SELECT cand_id, work_type, primary_topic_id FROM candidates WHERE in_library = 0")
    return [(int(r[0]), r[1], r[2]) for r in rows]


def _not_english(conn: sqlite3.Connection) -> Set[int]:
    """Candidates not in the library whose stored language is set and is not English. A store from before the
    column existed, opened read-only, knows no language, so nothing is removed."""
    if "language" not in _columns(conn):
        return set()
    rows = conn.execute("SELECT cand_id FROM candidates WHERE in_library = 0 AND language IS NOT NULL "
                        "AND language != '' AND lower(language) != ?", (ENGLISH,))
    return {int(r[0]) for r in rows}


def _not_papers(conn: sqlite3.Connection) -> Dict[int, str]:
    """Candidates not in the library that are not a paper, with the reason."""
    out: Dict[int, str] = {}
    for cand_id, title, work_type in conn.execute("SELECT cand_id, title, work_type FROM candidates "
                                                  "WHERE in_library = 0"):
        reason = not_a_paper(title, work_type)
        if reason is not None:
            out[int(cand_id)] = reason
    return out


def _retracted(conn: sqlite3.Connection) -> Set[int]:
    """Candidates not in the library flagged retracted or withdrawn. A store from before the column existed,
    opened read-only, knows of none."""
    if "retracted" not in _columns(conn):
        return set()
    return {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 0 AND retracted IN (1, 2)")}


def lacking_identifier(conn: sqlite3.Connection, among: Optional[Iterable[int]] = None,
                       library: bool = False) -> Set[int]:
    """Candidates with no DOI and no other identifier stored or in a matched alert link: the one test the
    no_identifier cut and triage's no-identifier flag share, so the two never disagree. `among` limits it to
    those candidates; `library` False leaves library papers out, as the cut does."""
    have = _columns(conn)
    others = " AND ".join(f"({c} IS NULL OR {c} = '')" for c in ID_COLUMNS if c in have)
    sql = "SELECT cand_id FROM candidates WHERE (doi IS NULL OR doi = '')" + (f" AND {others}" if others else "")
    if not library:
        sql += " AND in_library = 0"
    bare = {int(r[0]) for r in conn.execute(sql)}
    if among is not None:
        bare &= {int(c) for c in among}
    if not bare:
        return bare
    for cand_id, url in conn.execute("SELECT cand_id, resolved_url FROM alert_listings WHERE cand_id IS NOT NULL "
                                     "AND resolved_url IS NOT NULL AND resolved_url != ''"):
        if int(cand_id) in bare and link_identifies(str(url)):
            bare.discard(int(cand_id))
    return bare


def _no_identifier(conn: sqlite3.Connection) -> Set[int]:
    """Candidates not in the library with no DOI and no other identifier stored or in a matched alert link."""
    return lacking_identifier(conn)


no_identifier_ids = _no_identifier       # the status snapshot counts what the cut would remove


def link_identifies(url: str) -> bool:
    """Whether an alert's target link names the paper by an identifier the no_identifier cut accepts."""
    if "books.google." in url.lower():
        return True             # a Google Books link stands for the book's ISBN
    return any(lead.kind in ID_LEADS for lead in leads(url))


def _sightings(conn: sqlite3.Connection) -> Dict[int, List[Tuple[str, str]]]:
    out: Dict[int, List[Tuple[str, str]]] = {}
    for cand_id, feed, detail in conn.execute("SELECT cand_id, feed, detail FROM sightings"):
        out.setdefault(int(cand_id), []).append((feed, detail))
    return out


def _retired(cands: List[Tuple[int, Optional[str], Optional[str]]], sightings: Dict[int, List[Tuple[str, str]]],
             followed: Followed) -> Set[int]:
    return {c for c, _, _ in cands if sightings.get(c) and not any(followed.follows(f, d) for f, d in sightings[c])}


def removal_sets(conn: sqlite3.Connection, data_dir: Path, names: AbstractSet[str],
                 exclude: AbstractSet[str] = frozenset(), alerts_on: bool = True) -> Removal:
    """What each named cut (of BY_STORED) removes from the stored candidates, `exclude` (topic_exclude) taken
    off the followed topics. A list file that cannot be read leaves `retired` and `primary_topic` empty, with a
    note saying so."""
    out = Removal()
    asked = [n for n in BY_STORED if n in names]
    if not asked:
        return out
    cands = _candidates(conn)
    if LANGUAGE in asked:
        out.removed[LANGUAGE] = _not_english(conn)
    if TYPES in asked:
        out.removed[TYPES] = {c for c, work_type, _ in cands if not kept_type(work_type)}
    if RETRACTED in asked:
        out.removed[RETRACTED] = _retracted(conn)
    if NO_IDENTIFIER in asked:
        out.removed[NO_IDENTIFIER] = _no_identifier(conn)
    if NOTICES in asked:
        out.reasons = _not_papers(conn)
        out.removed[NOTICES] = set(out.reasons)
    if RETIRED not in asked and PRIMARY_TOPIC not in asked:
        return out
    topics = kept_topics(conn, exclude)
    sightings = _sightings(conn)
    if RETIRED in asked:
        try:
            lists = load_lists(lists_dir(data_dir))
        except ListError as exc:
            out.notes.append(f"retired: not applied, the lists are unreadable: {exc}")
            out.removed[RETIRED] = set()
        else:
            out.removed[RETIRED] = _retired(cands, sightings, followed_sources(lists, topics, alerts_on))
            if exclude and topics is not None:
                before = _retired(cands, sightings, followed_sources(lists, kept_topics(conn), alerts_on))
                out.by_exclusion = out.removed[RETIRED] - before
    if PRIMARY_TOPIC in asked:
        out.removed[PRIMARY_TOPIC] = set()
        if topics is None:
            out.notes.append("primary_topic: no topic list stored yet; nothing removed")
            return out
        followed_topics = set(topics)
        for c, _, primary in cands:
            seen = sightings.get(c)
            if not seen or any(f != "topic" for f, _ in seen):
                continue
            if primary is None:
                out.unknown_primary.add(c)
            elif primary not in followed_topics:
                out.removed[PRIMARY_TOPIC].add(c)
    return out


def excluded(conn: sqlite3.Connection, data_dir: Path, on: AbstractSet[str],
             exclude: AbstractSet[str] = frozenset(), alerts_on: bool = True) -> Removal:
    """The removal sets of the cuts that are on (centered aside): their union is not enriched, scored or
    triaged. `exclude` is topic_exclude; `alerts_on` whether the scholar_alert feed runs."""
    return removal_sets(conn, data_dir, set(on) & set(BY_STORED), exclude, alerts_on)


def alerts_feed_on(cfg: Any) -> bool:
    """The scholar_alert feed is on when its account is set and the feed is configured."""
    return bool(cfg.scholar_imap_user) and "scholar_alert" in cfg.discovery_feeds


def on_line(on: Iterable[str]) -> str:
    names = [n for n in DISCOVERY_CUTS if n in set(on)]
    return "Cuts on: " + (", ".join(names) if names else "none")
