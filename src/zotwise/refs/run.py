"""One reference resolution over the library and corpus, and its status.

Used by `zotwise refs resolve` and by ingest, after extraction and before render. Order: OpenAlex lists
due for refetch, then key citation strings (the given papers first, then the backlog), then the `citations` table.
An outage on either service logs and continues; the table is rebuilt from whatever resolved.
"""

import json
import logging
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import Config
from .cache import CROSSREF_NAME, CROSSREF_SCHEMA, OPENALEX_NAME, OPENALEX_SCHEMA, open_cache, open_cache_readonly
from .client import JsonClient, crossref_client, openalex_client
from .crossref import MATCHED, UNMATCHED, ResolveStats, pending, resolve_strings, string_hash
from .graph import Cites, build_rows, load_matched, load_works, write_rows
from .openalex import FetchStats, due_by_reason, due_items, fetch_lists
from .recheck import RecheckStats, recheck_matches

logger = logging.getLogger(__name__)

SIGNAL_SHARE = 0.4      # 40% or more of a paper's key citations unmatched: a sign the bibliography was misread
SIGNAL_MIN = 5          # ... with at least 5 key citations


@dataclass(frozen=True)
class Clients:
    crossref: JsonClient
    openalex: JsonClient


def make_clients(cfg: Config) -> Clients:
    return Clients(crossref=crossref_client(cfg.crossref_mailto), openalex=openalex_client(cfg.openalex_api_key))


def corpus_cites(paths: Sequence[Path]) -> Cites:
    """Item key -> key_citations of its newest JSON. A record without the field has none."""
    out: Cites = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, json.JSONDecodeError) as exc:
            logger.warning("refs: %s unreadable, its key citations skipped: %s", path.name, exc)
            continue
        out[path.stem] = [c for c in record.get("key_citations") or [] if isinstance(c, dict)]
    return out


def _strings(cites: Cites, first: Sequence[str]) -> List[str]:
    """Every reference string, the given papers' first (in that order), then the rest by item key."""
    keys = [k for k in first if k in cites] + sorted(k for k in cites if k not in set(first))
    return [c["reference_string"] for k in keys for c in cites[k] if isinstance(c.get("reference_string"), str)]


@dataclass
class ResolveSummary:
    openalex_due: int = 0
    openalex: FetchStats = field(default_factory=FetchStats)
    strings_due: int = 0
    crossref: ResolveStats = field(default_factory=ResolveStats)
    recheck: RecheckStats = field(default_factory=RecheckStats)
    edges_changed: bool = False

    def lines(self) -> List[str]:
        out = [f"OpenAlex: {self.openalex.fetched} of {self.openalex_due} due items fetched"
               + (f", {self.openalex.failed} failed (not cached)" if self.openalex.failed else "")]
        if self.recheck.due:
            out.append(f"Re-check of matches: {self.recheck.checked} of {self.recheck.due} checked, "
                       f"{len(self.recheck.demoted)} demoted to unmatched"
                       + (f", {self.recheck.failed} failed (kept for the next run)" if self.recheck.failed else ""))
        out += [f"Crossref: {self.crossref.queried} of {self.strings_due} due strings queried, "
                f"{self.crossref.matched} matched, {self.crossref.unmatched} unmatched"
                + (f", {self.crossref.failed} failed (not cached)" if self.crossref.failed else ""),
                f"Citations table: {'changed' if self.edges_changed else 'unchanged'}"]
        out += [f"Stopped: {s}" for s in (self.openalex.stopped, self.recheck.stopped, self.crossref.stopped) if s]
        return out


def resolve(cfg: Config, items: List[Dict[str, Any]], paths: Sequence[Path], clients: Clients,
            first: Sequence[str] = (), limit: Optional[int] = None, now: Optional[datetime] = None) -> ResolveSummary:
    """Fetch, resolve, rebuild. `limit` caps each kind of lookup (OpenAlex items, Crossref strings)."""
    now = now or datetime.now(timezone.utc)
    summary = ResolveSummary()
    cites = corpus_cites(paths)
    # Imported here: the ingest package imports this module, so a top-level import would be circular.
    from ..ingest import state as st
    oa: Optional[sqlite3.Connection] = None
    cr: Optional[sqlite3.Connection] = None
    state: Optional[sqlite3.Connection] = None
    try:
        # Opened inside the try, so a store that fails to open still closes the ones opened before it.
        oa = open_cache(cfg.refs_dir / OPENALEX_NAME, OPENALEX_SCHEMA, "works")
        cr = open_cache(cfg.refs_dir / CROSSREF_NAME, CROSSREF_SCHEMA, "strings")
        state = st.connect(cfg.state_path)
        due = due_items(items, oa, now, cfg.openalex_refetch_days)
        summary.openalex_due = len(due)
        summary.openalex = fetch_lists(clients.openalex, due[:limit] if limit else due, oa, now)
        # The one-time re-check runs before the pending strings, so a demoted match is not
        # counted as due again in the same run; it waits 90 days like any unmatched string.
        summary.recheck = recheck_matches(clients.crossref, cr, now, limit)
        todo = pending(_strings(cites, first), cr, now, cfg.crossref_retry_days)
        summary.strings_due = len(todo)
        summary.crossref = resolve_strings(clients.crossref, todo[:limit] if limit else todo, cr, now)
        rows = build_rows(items, cites, load_works(oa), load_matched(cr))
        summary.edges_changed = write_rows(state, rows, now)
    finally:
        for conn in (oa, cr, state):
            if conn is not None:
                conn.close()
    return summary


def plan(cfg: Config, items: List[Dict[str, Any]], paths: Sequence[Path], now: Optional[datetime] = None) -> Dict[str, Any]:
    """What a resolve would look up, from the caches read-only: for dry runs. No network.
    `openalex_reasons` counts the due items by why they are due (openalex.due_reason)."""
    now = now or datetime.now(timezone.utc)
    oa = open_cache_readonly(cfg.refs_dir / OPENALEX_NAME)
    cr = open_cache_readonly(cfg.refs_dir / CROSSREF_NAME)
    try:
        due = due_by_reason(items, oa, now, cfg.openalex_refetch_days)
        reasons: Dict[str, int] = {}
        for _, reason in due:
            reasons[reason] = reasons.get(reason, 0) + 1
        return {"openalex_due": len(due), "openalex_reasons": reasons,
                "strings_due": len(pending(_strings(corpus_cites(paths), ()), cr, now, cfg.crossref_retry_days))}
    finally:
        for conn in (oa, cr):
            if conn is not None:
                conn.close()


def _retracted(oa: Optional[sqlite3.Connection], items: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], int]:
    """Library items OpenAlex marks retracted (current library only, by item key order),
    and how many library items have the flag known at all."""
    if oa is None:
        return [], 0
    have = {r["name"] for r in oa.execute("PRAGMA table_info(works)")}
    if "is_retracted" not in have:
        return [], 0      # a cache from before the flag: nothing known yet
    flags = {r["item_key"]: r["is_retracted"] for r in oa.execute("SELECT item_key, is_retracted FROM works")}
    library = {i["item_key"]: i for i in items}
    rows = [{"item_key": k, "title": library[k].get("title") or ""} for k in sorted(library) if flags.get(k) == 1]
    # Only items with a DOI are in the "items OpenAlex knows" count it is shown against.
    return rows, sum(1 for k, i in library.items() if i.get("doi") and flags.get(k) is not None)


def retracted_for(cfg: Config, items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    oa = open_cache_readonly(cfg.refs_dir / OPENALEX_NAME)
    try:
        return _retracted(oa, items)[0]
    finally:
        if oa is not None:
            oa.close()


def _string_status(cr: Optional[sqlite3.Connection]) -> Dict[str, str]:
    if cr is None:
        return {}
    return {r["ref_hash"]: r["status"] for r in cr.execute("SELECT ref_hash, status FROM strings")}


def signal(cites: Cites, status_of: Dict[str, str], share: float = SIGNAL_SHARE,
           minimum: int = SIGNAL_MIN) -> List[Dict[str, Any]]:
    """Papers with `minimum`+ key citations (5) of which `share` (40%) or more are unmatched."""
    out = []
    for key in sorted(cites):
        texts: List[str] = [c["reference_string"] for c in cites[key] if isinstance(c.get("reference_string"), str)]
        unmatched = len([t for t in texts if status_of.get(string_hash(t)) == UNMATCHED])
        if len(texts) >= minimum and unmatched / len(texts) >= share:
            out.append({"item_key": key, "unmatched": unmatched, "total": len(texts)})
    return out


def signal_for(cfg: Config, paths: Sequence[Path]) -> List[Dict[str, Any]]:
    cr = open_cache_readonly(cfg.refs_dir / CROSSREF_NAME)
    try:
        return signal(corpus_cites(paths), _string_status(cr), cfg.unmatched_signal_share,
                      cfg.unmatched_signal_min)
    finally:
        if cr is not None:
            cr.close()


def status(cfg: Config, items: List[Dict[str, Any]], paths: Sequence[Path]) -> Dict[str, Any]:
    """`refs status`: coverage, key citations by outcome, per-paper unmatched share, edges by layer."""
    cites = corpus_cites(paths)
    rule = (cfg.unmatched_signal_share, cfg.unmatched_signal_min)
    oa = open_cache_readonly(cfg.refs_dir / OPENALEX_NAME)
    cr = open_cache_readonly(cfg.refs_dir / CROSSREF_NAME)
    try:
        works = load_works(oa)
        status_of = _string_status(cr)
        retracted, flag_known = _retracted(oa, items)
    finally:
        for conn in (oa, cr):
            if conn is not None:
                conn.close()
    with_doi = [i for i in items if i.get("doi")]
    coverage = {
        "library": len(items), "no_doi": len(items) - len(with_doi),
        "with_list": sum(1 for i in with_doi if i["item_key"] in works and works[i["item_key"]].has_list),
        "without_list": sum(1 for i in with_doi if i["item_key"] in works and not works[i["item_key"]].has_list),
        "not_in_openalex": sum(1 for i in with_doi if i["item_key"] in works and not works[i["item_key"]].work_id),
        "not_fetched": sum(1 for i in with_doi if i["item_key"] not in works),
        "flag_known": flag_known,
    }
    per_paper = []
    counts = {"total": 0, MATCHED: 0, UNMATCHED: 0, "pending": 0}
    for key in sorted(cites):
        texts = [c["reference_string"] for c in cites[key] if isinstance(c.get("reference_string"), str)]
        got = [status_of.get(string_hash(t), "pending") for t in texts]
        for g in got:
            counts[g] += 1
        counts["total"] += len(texts)
        per_paper.append({"item_key": key, "total": len(texts), "unmatched": got.count(UNMATCHED),
                          "pending": got.count("pending")})
    edges = {"openalex_only": 0, "key_only": 0, "both": 0, "outside_library_dois": 0}
    from ..ingest import state as st
    state = st.open_readonly(cfg.state_path)
    if state is not None:
        try:
            for r in state.execute("SELECT cited_key, in_openalex, key_citation FROM citations"):
                if r["cited_key"] is None:
                    edges["outside_library_dois"] += 1
                elif r["in_openalex"] and r["key_citation"]:
                    edges["both"] += 1
                elif r["in_openalex"]:
                    edges["openalex_only"] += 1
                else:
                    edges["key_only"] += 1
        except sqlite3.OperationalError:
            pass   # a state database from before the citations table: no edges yet
        finally:
            state.close()
    unique = {string_hash(c["reference_string"]) for k in cites for c in cites[k]
              if isinstance(c.get("reference_string"), str)}
    return {"coverage": coverage, "key_citations": counts, "unique_strings": len(unique),
            "per_paper": per_paper, "edges": edges, "signal": signal(cites, status_of, *rule), "signal_rule": rule,
            "retracted": retracted}
