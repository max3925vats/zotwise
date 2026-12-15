"""`zotwise discovery explore migrate [--dry-run]`: the papers held for explore become one explore run, LOOKBACK.

The weekly run's old two-year look-back pulled them in through the citation and s2_similar feeds; each such
sighting names its seed (the detail). The seeds are rebuilt from those sightings, then four rules apply, in this
order, the first that fits deciding:
1. a seed that is a Reference paper is ignored;
2. a seed no longer in Zotero is ignored;
3. a seed that is not a journal article is ignored;
4. a classic's citers are dropped (its similar papers stay): a seed with more citers than `explore_classics_line`
   over the last two years, the window the look-back asked and explore uses, by OpenAlex's count (one request per
   seed the first three rules leave, as explore's estimate sends). A seed without an OpenAlex ID is counted by its
   citation sightings in the store instead, of citers published in the same window, which can only be lower (the
   types cut dropped some). `--dry-run`
   sends nothing and counts every seed by the store, so it may find fewer classics than the migration will.
A citing work that named none of its seeds (`unattributed`) has no seed and is dropped too. Dropped papers keep
their rows, marked with the rule: nothing is deleted, and they stay held out of the weekly run. Nothing is triaged.
Running it again rebuilds the same rows (the run is replaced, not added to).
"""

import argparse
import json
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, result, say
from ...lock import DISCOVERY, LockHeld, locks
from ...exit_codes import EXIT_LOCK
from ...net.http import JsonClient
from ...net.services import openalex_client
from ..feeds.citation import UNATTRIBUTED
from ..recent_seeds import NOT_JOURNAL, seed_skip
from ..reference import REFERENCE
from ..store import normalize_doi, open_store, open_store_readonly, store_path
from .estimate import count_citers, openalex_ids, window_start
from .tables import CITERS, SIMILAR, ExploreRun, ensure, has_tables, save_run

LOOKBACK = "Look-back, Nov to Dec 2026"
TARGET = "lookback:Nov to Dec 2026"
REFERENCE_SEED, GONE, NOT_JOURNAL_SEED, CLASSIC, NO_SEED = (
    "Reference seed", "seed gone from Zotero", "seed not a journal article", "classic's citers", "no seed")
RULES = (REFERENCE_SEED, GONE, NOT_JOURNAL_SEED, CLASSIC, NO_SEED)
SOURCE_OF = {"citation": CITERS, "s2_similar": SIMILAR}


def _end(text: str, out: Optional[TextIO]) -> None:
    """The last line: shown in the ordinary output, and the one line under --quiet."""
    say(text, out)
    result(text, out)


@dataclass
class SeedInfo:
    doi: str
    title: str = ""
    item_key: str = ""
    collections: Tuple[str, ...] = ()
    reference: bool = False
    rule: Optional[str] = None        # why it is ignored (rules 1 to 3); None for a seed
    classic: bool = False
    citers: int = 0                   # OpenAlex's count of citers in the window, or the store's
    counted_by: str = "store"         # OpenAlex or store


@dataclass
class Plan:
    seeds: Dict[str, SeedInfo] = field(default_factory=dict)
    rows: List[Tuple[int, str, str, Optional[str]]] = field(default_factory=list)   # cand, seed, source, dropped
    held: int = 0

    def papers_by_rule(self) -> Dict[str, int]:
        """Papers left out, by the rule of their first row, counting only papers no kept row keeps."""
        kept = {c for c, _s, _src, d in self.rows if d is None}
        first: Dict[int, str] = {}
        for c, _s, _src, d in self.rows:
            if d is not None and c not in kept:
                first.setdefault(c, d)
        return dict(Counter(first.values()))

    def kept_papers(self) -> int:
        return len({c for c, _s, _src, d in self.rows if d is None})

    def kept_seeds(self) -> int:
        return len({s for _c, s, _src, d in self.rows if d is None})


def plan(conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], classics_line: int,
         collection_names: Optional[Dict[str, str]] = None,
         count: Optional[Callable[[str], Optional[int]]] = None, now: Optional[datetime] = None) -> Plan:
    """What the migration would write, from the held papers' seed sightings and the inventory. `count`: a seed
    DOI's citers in the window from OpenAlex, None when it cannot be counted (the store's count is used). The
    store's count takes only citers published in the same two-year window (`now` back), so it never exceeds the
    count it stands in for: a citer with only a year counts from 1 January, one with no date not at all."""
    names = collection_names or {}
    by_doi = {d: i for i in items if (d := normalize_doi(i.get("doi")))}
    held = {int(r[0]) for r in conn.execute("SELECT cand_id FROM held_for_explore")}
    out = Plan(held=len(held))
    sightings = conn.execute("SELECT cand_id, feed, detail FROM sightings WHERE feed IN ('citation', 's2_similar') "
                             "AND cand_id IN (SELECT cand_id FROM held_for_explore)").fetchall()
    since = window_start((now or datetime.now(timezone.utc)).date(), 2).isoformat()
    citers = Counter(str(r[0]) for r in conn.execute(
        "SELECT g.detail FROM sightings g JOIN candidates c USING (cand_id) WHERE g.feed = 'citation' "
        "AND COALESCE(c.pub_date, CASE WHEN c.year IS NOT NULL THEN c.year || '-01-01' END) >= ?", (since,)))
    for cand_id, feed, detail in sightings:
        seed = str(detail)
        if seed == UNATTRIBUTED:
            out.rows.append((int(cand_id), seed, SOURCE_OF[feed], NO_SEED))
            continue
        info = out.seeds.get(seed) or _seed(seed, by_doi.get(seed), citers[seed], classics_line, names, count)
        out.seeds[seed] = info
        dropped = info.rule or (CLASSIC if info.classic and feed == "citation" else None)
        out.rows.append((int(cand_id), seed, SOURCE_OF[feed], dropped))
    return out


def _seed(doi: str, item: Optional[Dict[str, Any]], citers: int, line: int, names: Dict[str, str],
          count: Optional[Callable[[str], Optional[int]]]) -> SeedInfo:
    if item is None:
        return SeedInfo(doi, rule=GONE, citers=citers)
    info = SeedInfo(doi, str(item.get("title") or "").strip(), str(item.get("item_key") or ""),
                    tuple(sorted(names.get(k, k) for k in item.get("collections") or [])), bool(item.get(REFERENCE)),
                    citers=citers)
    if info.reference:
        info.rule = REFERENCE_SEED
    elif seed_skip(item, allow_reference=True) == NOT_JOURNAL:
        info.rule = NOT_JOURNAL_SEED
    if info.rule is None and count is not None:
        asked = count(doi)
        if asked is not None:
            info.citers, info.counted_by = asked, "OpenAlex"
    info.classic = info.rule is None and info.citers > line
    return info


def apply(conn: sqlite3.Connection, p: Plan, now: datetime) -> None:
    """Replaces the LOOKBACK run's rows with the plan's; one transaction."""
    ensure(conn)
    with conn:
        for table in ("explore_papers", "explore_seeds"):
            conn.execute(f"DELETE FROM {table} WHERE name = ?", (LOOKBACK,))
        conn.executemany("INSERT OR IGNORE INTO explore_papers (name, cand_id, seed_doi, source, dropped) "
                         "VALUES (?,?,?,?,?)", [(LOOKBACK, *row) for row in p.rows])
        pulled = Counter(s for _c, s, _src, _d in p.rows)
        conn.executemany(
            "INSERT INTO explore_seeds (name, doi, title, item_key, collections, reference, classic, citers, skipped, "
            "pulled) VALUES (?,?,?,?,?,?,?,?,?,?)",
            [(LOOKBACK, s.doi, s.title, s.item_key, json.dumps(list(s.collections)), int(s.reference),
              int(s.classic), s.citers, s.rule, pulled[s.doi]) for s in p.seeds.values()])
        save_run(conn, ExploreRun(LOOKBACK, TARGET, now.isoformat(), 2, {"migrated": True}, None, None,
                                  {"held": p.held, "kept": p.kept_papers(), "dropped": p.papers_by_rule()}))


def lines(p: Plan) -> List[str]:
    ignored = Counter(s.rule for s in p.seeds.values() if s.rule)
    classics = sorted((s for s in p.seeds.values() if s.classic), key=lambda s: -s.citers)
    by_rule = p.papers_by_rule()
    out = [f"Held for explore: {p.held:,} papers; {len(p.seeds)} seeds in their sightings",
           "Seeds ignored: " + (", ".join(f"{ignored[r]} {r}" for r in RULES if ignored[r]) or "none"),
           f"Classics: {len(classics)}",
           *(f"  {s.citers:,} citers ({s.counted_by})  {s.title[:80]} ({s.doi})" for s in classics),
           f"Seeds counted by OpenAlex {sum(1 for s in p.seeds.values() if s.counted_by == 'OpenAlex')}, by the "
           f"store {sum(1 for s in p.seeds.values() if s.rule is None and s.counted_by == 'store')}",
           "Papers left out, by the first rule that applies: "
           + (", ".join(f"{r} {by_rule[r]:,}" for r in RULES if by_rule.get(r)) or "none"),
           f"Kept: {p.kept_papers():,} papers from {p.kept_seeds()} seeds"]
    return out


def counter(conn: sqlite3.Connection, client: JsonClient, now: datetime) -> Callable[[str], Optional[int]]:
    """A seed DOI's citers over the last two years by OpenAlex, its ID looked up first when not known yet; None
    when OpenAlex has no ID for it."""
    since = window_start(now.date(), 2)

    def count(doi: str) -> Optional[int]:
        ids = openalex_ids(client, conn, [doi], now)
        if doi not in ids:
            return None
        return count_citers(client, ids[doi], since, False)
    return count


def migrate_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace,
                    out: Optional[TextIO]) -> int:
    names = _collection_names(cfg)
    now = datetime.now(timezone.utc)
    if args.dry_run:
        conn = open_store_readonly(store_path(cfg.data_dir))
        if conn is None:
            say("No store yet: nothing to migrate", out)
            return 0
        try:
            p = plan(conn, items, cfg.explore_classics_line, names, now=now)
        finally:
            conn.close()
        for line in lines(p):
            say(line, out)
        _end(f"migrate (dry run, classics by the store's counts): {p.kept_papers():,} papers would form "
               f"{LOOKBACK!r}; nothing sent, nothing written", out)
        return 0
    try:
        with locks(cfg.data_dir, (DISCOVERY,), f"discovery explore migrate {args.run_id}", lambda m: say(m, out)):
            conn = open_store(store_path(cfg.data_dir))
            try:
                ensure(conn)
                p = plan(conn, items, cfg.explore_classics_line, names,
                         counter(conn, openalex_client(cfg.openalex_api_key), now), now)
                apply(conn, p, now)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    for line in lines(p):
        say(line, out)
    _end(f"migrate: {p.kept_papers():,} papers in {LOOKBACK!r}; `zotwise discovery explore show {LOOKBACK!r}`",
           out)
    return 0


def _collection_names(cfg: Config) -> Dict[str, str]:
    from ...ingest.collections import SEP, _paths
    try:
        cols = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8")).get("collections") or []
    except (OSError, ValueError, AttributeError):
        return {}
    return {k: SEP.join(p) for k, p in _paths({c["key"]: c for c in cols}).items()}


__all__ = ["CLASSIC", "GONE", "LOOKBACK", "NOT_JOURNAL_SEED", "NO_SEED", "Plan", "REFERENCE_SEED", "RULES", "apply",
           "has_tables", "lines", "migrate_command", "plan"]
