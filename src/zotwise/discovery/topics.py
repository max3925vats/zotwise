"""The topic feed's list and `zotwise discovery topics`.

A topic is a candidate when at least TOPIC_MIN_PAPERS library papers have it as their OpenAlex primary topic.
It is kept when it is also specific: at least TOPIC_MIN_RATIO library papers per 1,000 works OpenAlex gave it
as primary topic over the last 365 days. The yearly counts come from `group_by=primary_topic.id` list calls,
at most TOPICS_PER_CALL IDs each (more than 10 topic IDs drops OpenAlex to 1 request per second).

Topics in `topic_exclude` (config) are never followed, whatever the rule says: they are taken off the kept list
when it is read (`followed_ids`), never when it is stored, so changing the setting needs no recomputation, and
`discovery topics` marks them `excluded`.

The list is stored with every candidate topic, its counts and whether it was kept, and with the rule it was
computed under (TOPIC_RULE). A list from another rule, or one computed TOPIC_REDO_GROWTH library items ago,
is due. A recomputation that cannot finish (budget, outage) leaves the last stored list in use and says so.
"""

import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, TextIO, Tuple

from ..console import alert, say
from ..net.http import JsonClient, NetworkError
from ..net.services import OPENALEX_API
from .library_oa import library_dois, lookup, topics_due
from .records import short_openalex_id
from .reference import learning

TOPIC_MIN_PAPERS = 5
TOPIC_MIN_RATIO = 2.0         # library papers per 1,000 works a year
TOPIC_REDO_GROWTH = 50
TOPICS_PER_CALL = 10
YEAR_DAYS = 365
# 1: at least 5 library papers. 2: and the ratio above. Raise it when the rule changes.
TOPIC_RULE = 2


@dataclass(frozen=True)
class StoredList:
    computed_at: str
    library_size: int
    rule: Optional[int]
    topics: List[Dict[str, Any]]      # every candidate topic; `kept` False for one the ratio dropped

    @property
    def kept(self) -> List[Dict[str, Any]]:
        # A rule 1 list holds only kept topics and has no `kept` field.
        return [t for t in self.topics if t.get("kept", True)]


def followed_ids(topics: Sequence[Dict[str, Any]], exclude: AbstractSet[str] = frozenset()) -> List[str]:
    """The IDs of the kept topics the feed follows: kept by the rule and not excluded."""
    return [t["id"] for t in topics if t.get("kept", True) and t["id"] not in exclude]


def latest_topic_list(conn: Optional[sqlite3.Connection]) -> Optional[StoredList]:
    """The newest stored list; None when there is none."""
    if conn is None:
        return None
    try:
        row = conn.execute("SELECT * FROM topic_lists ORDER BY computed_at DESC LIMIT 1").fetchone()
    except sqlite3.OperationalError:
        return None   # a store from before the table existed, opened read-only
    if row is None:
        return None
    keys = row.keys() if hasattr(row, "keys") else []
    rule = row["rule"] if "rule" in keys else None
    return StoredList(row["computed_at"], int(row["library_size"]), rule, json.loads(row["topics"]))


def topic_list_due(conn: Optional[sqlite3.Connection], library_size: int) -> bool:
    latest = latest_topic_list(conn)
    return (latest is None or latest.rule != TOPIC_RULE
            or library_size >= latest.library_size + TOPIC_REDO_GROWTH)


def library_topic_counts(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Every primary topic held by TOPIC_MIN_PAPERS or more library papers, most held first; Reference papers
    (reference.py) are not counted."""
    dois = set(library_dois(learning(items)))
    names: Dict[str, str] = {}
    counts: Counter = Counter()
    for doi, topic_id, name in conn.execute("SELECT doi, topic_id, topic_name FROM library_topics "
                                            "WHERE topic_id IS NOT NULL"):
        if doi in dois:
            counts[topic_id] += 1
            names[topic_id] = name
    return [{"id": t, "name": names[t], "papers": n}
            for t, n in sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])) if n >= TOPIC_MIN_PAPERS]


def yearly_works(client: JsonClient, topic_ids: Sequence[str], now: datetime) -> Tuple[Dict[str, int], int]:
    """(topic -> works with it as primary topic over the last year, requests made). A topic OpenAlex
    leaves out of the groups had none.

    Raises:
        NetworkError: a request failed (BudgetExhausted included); the caller keeps the old list.
    """
    since = (now - timedelta(days=YEAR_DAYS)).date().isoformat()
    works: Dict[str, int] = {t: 0 for t in topic_ids}
    requests = 0
    for start in range(0, len(topic_ids), TOPICS_PER_CALL):
        ids = list(topic_ids[start:start + TOPICS_PER_CALL])
        requests += 1
        body = client.get(f"{OPENALEX_API}/works", {"filter": f"primary_topic.id:{'|'.join(ids)},"
                                                              f"from_publication_date:{since}",
                                                    "group_by": "primary_topic.id"})
        if body is None:
            raise NetworkError(f"HTTP 404 from {OPENALEX_API}/works (group_by)", outage=False, status=404)
        for group in body.get("group_by") or []:
            key = short_openalex_id(str(group.get("key") or ""))
            if key in works:
                works[key] = int(group.get("count") or 0)
    return works, requests


def ratio(papers: int, works: int) -> Optional[float]:
    """Library papers per 1,000 yearly works; None when OpenAlex gave the topic no works this year."""
    return None if works <= 0 else round(papers * 1000.0 / works, 2)


def apply_rule(candidates: List[Dict[str, Any]], works: Dict[str, int]) -> List[Dict[str, Any]]:
    """Each candidate topic with its yearly works, ratio and kept flag. A topic with no works this year
    is dropped: it would return nothing."""
    out = []
    for t in candidates:
        n = works.get(t["id"], 0)
        r = ratio(t["papers"], n)
        out.append({**t, "works_365": n, "ratio": r, "kept": r is not None and r >= TOPIC_MIN_RATIO})
    return out


def compute_topic_list(client: JsonClient, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                       now: datetime) -> Tuple[List[Dict[str, Any]], int]:
    """The list under the current rule, stored; (every candidate topic, requests made).

    Raises:
        NetworkError: a yearly count request failed; nothing is stored.
    """
    candidates = library_topic_counts(conn, items)
    works, requests = yearly_works(client, [t["id"] for t in candidates], now)
    topics = apply_rule(candidates, works)
    conn.execute("INSERT OR REPLACE INTO topic_lists (computed_at, library_size, topics, rule) VALUES (?,?,?,?)",
                 (now.isoformat(), len(learning(items)), json.dumps(topics), TOPIC_RULE))
    conn.commit()
    return topics, requests


@dataclass
class TopicList:
    ids: List[str] = field(default_factory=list)
    computed_at: Optional[str] = None
    recomputed: bool = False
    note: Optional[str] = None     # why a stale list is in use, or why there is none
    requests: int = 0              # library lookups and yearly counts made to recompute it


def recompute(client: JsonClient, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
              now: datetime) -> Tuple[Optional[List[Dict[str, Any]]], int, Optional[str]]:
    """(topics or None, requests, problem): fill missing library topics, then count and store the list."""
    stats = lookup(client, conn, topics_due(conn, items, now), now, "library topics (OpenAlex)")
    if stats.stopped is not None or stats.failed:
        return None, stats.requests, stats.stopped or f"{stats.failed} library DOIs failed"
    try:
        topics, requests = compute_topic_list(client, conn, items, now)
    except NetworkError as exc:
        return None, stats.requests, f"yearly counts failed: {exc}"
    return topics, stats.requests + requests, None


def ensure_topic_list(client: JsonClient, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]],
                      now: datetime, exclude: AbstractSet[str] = frozenset()) -> TopicList:
    """The stored list's kept topics less the excluded ones, recomputed first when due. With no list at all a
    failed recomputation fails the topic feed."""
    if topic_list_due(conn, len(learning(items))):
        topics, requests, problem = recompute(client, conn, items, now)
        if topics is not None:
            return TopicList(followed_ids(topics, exclude), now.isoformat(), True, requests=requests)
        latest = latest_topic_list(conn)
        if latest is None:
            raise NetworkError(f"no topic list: computing it failed ({problem})", outage=False)
        return TopicList(followed_ids(latest.topics, exclude), latest.computed_at, False,
                         f"recomputing the topic list failed ({problem}); using the list of "
                         f"{latest.computed_at[:10]}", requests)
    latest = latest_topic_list(conn)
    assert latest is not None   # topic_list_due is False only when a list exists
    return TopicList(followed_ids(latest.topics, exclude), latest.computed_at)


def _status(t: Dict[str, Any], exclude: AbstractSet[str]) -> str:
    if t["id"] in exclude:
        return "excluded"
    return "kept" if t.get("kept", True) else "dropped"


def topics_lines(stored: StoredList, exclude: AbstractSet[str] = frozenset()) -> List[str]:
    """`discovery topics`: every candidate topic with its counts, kept, dropped or excluded (topic_exclude)."""
    kept = len(followed_ids(stored.topics, exclude))
    shown = {t["id"] for t in stored.topics}
    gone = sorted(x for x in exclude if x in shown)
    lines = [f"Topic list of {stored.computed_at[:10]} (rule {stored.rule or 1}): {kept} kept of "
             f"{len(stored.topics)} topics held by {TOPIC_MIN_PAPERS} or more library papers"
             + (f"; {len(gone)} excluded by topic_exclude" if gone else "")]
    if stored.rule != TOPIC_RULE:
        lines.append("  computed under an older rule (no yearly counts); the next run recomputes it, or run "
                     "`discovery topics --recompute`")
    lines.append(f"{'topic':<10} {'library':>7} {'works/yr':>9} {'per 1000':>8}  {'':<8} name")
    for t in stored.topics:
        works = t.get("works_365")
        r = t.get("ratio")
        lines.append(f"{t['id']:<10} {t['papers']:>7} {'-' if works is None else works:>9} "
                     f"{'-' if r is None else f'{r:.2f}':>8}  {_status(t, exclude):<8} "
                     f"{t.get('name') or ''}")
    return lines


def topics_command(client: JsonClient, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], now: datetime,
                   recompute_now: bool, out: Optional[TextIO], exclude: AbstractSet[str] = frozenset()) -> int:
    if recompute_now:
        topics, requests, problem = recompute(client, conn, items, now)
        say(f"discovery topics --recompute: {requests} OpenAlex requests", out)
        if topics is None:
            alert(f"Recomputing failed ({problem}); the stored list is unchanged", out)
            return 1
    stored = latest_topic_list(conn)
    if stored is None:
        alert("No topic list stored yet; run `discovery topics --recompute`", out)
        return 1
    for line in topics_lines(stored, exclude):
        say(line, out)
    return 0
