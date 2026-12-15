"""`zotwise discovery run --dry-run`: checks that a real run would work, and changes nothing.

It writes nothing at all: the store is opened read-only (never created or upgraded), no Zotero write, no window
moved, no model session, no note and no run log. In order:
- config and the watchlists load; the keys a run needs are there (openalex_api_key and s2_api_key in config, the
  alerts app password and, on the Batch API route, the Anthropic key in the Keychain; only their presence is
  checked, none is read or shown);
- the library and discovery locks, free or held (a real run waits for a held one);
- the store's schema: a store the next run would upgrade is said so, and the check stops there, since the counts
  below read the new schema;
- Zotero's local API answers, and the snapshot's seeds under the seed rule (recent_seeds.py) and its Reference
  papers;
- one small request per feed's service (a count or one page), to see each answers; arXiv and PubMed, which
  findpapers asks for the keyword and s2_similar feeds, get one request each too, and a failure there is a
  warning naming the service, never a failed check (findpapers goes on with its other sources);
- what a real run would do: the window, the feeds, the seeds, papers due for triage now, papers held for
  explore, and the triage usage caps.
Exit 0 when every check passed, 1 when any failed.
"""

import sqlite3
import subprocess
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

from ..config import Config
from ..console import alert, say
from ..legacy_names import keychain_services
from ..lock import BOTH, held_by, lock_path
from ..net.hosts import HostProfile, Lane, host
from ..net.http import HttpClient
from ..net.services import ARXIV_API_URL, CROSSREF_API, OPENALEX_API, USER_AGENT
from ..usage_caps import caps_for
from .alerts.imap import AlertAccessError, Source, close_session, open_session
from .feeds import Window
from .feeds.europepmc import EUROPEPMC_SEARCH
from .lists import ListError, lists_dir, load_lists
from .queue import due_now, held_out
from .recent_seeds import SEED_DAYS, pick_recent
from .reference import counts as reference_counts
from .s2 import S2_GRAPH
from .store import SCHEMA_VERSION, open_store_readonly, store_path
from .triage.apikey import KEYCHAIN_SERVICE as ANTHROPIC_SERVICE

OK, FAIL, NOTE, WARN = "ok", "FAIL", "note", "WARN"
IMAP_SERVICE = "zotwise-scholar-imap"
# Which service each feed asks, so one probe covers every feed of a service.
FEED_SERVICE = {"journal": "crossref", "preprint": "crossref", "author": "openalex", "topic": "openalex",
                "citation": "openalex", "europepmc": "europepmc", "s2_recs": "semanticscholar",
                "s2_similar": "semanticscholar", "keyword": "semanticscholar", "scholar_alert": "imap"}
# The further sources findpapers asks for a feed: probed once each, a failure only warned about.
FEED_EXTRA = {"keyword": "arxiv", "s2_similar": "pubmed"}
PUBMED_SEARCH = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
# The check's one PubMed request, well under NCBI's three a second without a key.
PUBMED_PROBE = HostProfile("pubmed", {"all": Lane(1.0, 1)}, {"get": "all"}, 1)


def pubmed_client() -> HttpClient:
    """NCBI's E-utilities for the check's one search: no key, no contact, the User-Agent only."""
    return HttpClient(host(PUBMED_PROBE), {"User-Agent": USER_AGENT}, {}, lambda url, params: "get")


@dataclass
class Probes:
    """What the check reaches outside with; tests replace each."""

    crossref: Any = None
    openalex: Any = None
    europepmc: Any = None
    s2: Any = None
    keychain: Callable[[Sequence[str]], bool] = field(default=lambda args: subprocess.run(
        ["security", "find-generic-password", *args], capture_output=True, check=False).returncode == 0)
    imap: Callable[[Source], None] = field(default=lambda src: close_session(open_session(src)))
    zotero_up: Callable[[], bool] = field(default=lambda: False)
    arxiv: Any = None       # read with get_text: arXiv answers Atom
    pubmed: Any = None


@dataclass
class Report:
    out: Optional[TextIO]
    failed: List[str] = field(default_factory=list)

    def line(self, state: str, what: str, text: str) -> None:
        if state == FAIL:
            self.failed.append(what)
            alert(f"{state:<4}  {what}: {text}", self.out)
        elif state == WARN:
            alert(f"{state:<4}  {what}: {text}", self.out)
        else:
            say(f"{state:<4}  {what}: {text}", self.out)


def _keys(cfg: Config, feeds: Sequence[str], probes: Probes, rep: Report) -> None:
    rep.line(OK if cfg.openalex_api_key else FAIL, "openalex key",
             "set in config.toml" if cfg.openalex_api_key else "no openalex_api_key in config.toml")
    if any(FEED_SERVICE.get(f) == "semanticscholar" for f in feeds):
        rep.line(OK if cfg.s2_api_key else NOTE, "semantic scholar key",
                 "set in config.toml" if cfg.s2_api_key else "no s2_api_key: the Semantic Scholar feeds run keyless")
    if cfg.triage_mode == "batch_api":
        found = any(probes.keychain(["-s", s]) for s in keychain_services(ANTHROPIC_SERVICE))
        rep.line(OK if found else FAIL, "anthropic key", "in the Keychain" if found else
                 f"no Keychain item {ANTHROPIC_SERVICE}: the Batch API route would stop")
    if "scholar_alert" in feeds and cfg.scholar_imap_user:
        found = any(probes.keychain(["-s", s, "-a", cfg.scholar_imap_user])
                    for s in keychain_services(IMAP_SERVICE))
        rep.line(OK if found else FAIL, "alerts password", "the weekly account's app password is in the Keychain"
                 if found else "no app password in the Keychain for the weekly alerts account")


def _locks(cfg: Config, rep: Report) -> None:
    parts = []
    for domain in BOTH:
        holder = held_by(lock_path(cfg.data_dir, domain))
        parts.append(f"{domain} {'held (' + holder.strip() + ')' if holder else 'free'}")
    rep.line(OK, "locks", "; ".join(parts) + " (a real run waits for a held lock)")


def _schema(conn: Optional[sqlite3.Connection], rep: Report) -> bool:
    """False when the next run would upgrade the store (the check stops: the counts read the new schema)."""
    if conn is None:
        rep.line(NOTE, "store", "none yet: the next --collect-only or real run creates it")
        return False
    version = int(conn.execute("PRAGMA user_version").fetchone()[0])
    if version < SCHEMA_VERSION:
        rep.line(NOTE, "store", f"schema {version}: the next --collect-only or real run upgrades it to "
                                f"{SCHEMA_VERSION}; the check stops here")
        return False
    rep.line(OK, "store", f"schema {version}, current")
    return True


def _probe(name: str, call: Callable[[], Any], rep: Report, feeds: Sequence[str], failed: str = FAIL) -> None:
    users = ", ".join(f for f in feeds if FEED_SERVICE.get(f) == name or FEED_EXTRA.get(f) == name)
    try:
        call()
    except Exception as exc:  # noqa: BLE001  any failure of a probe is the thing being checked
        rep.line(failed, name, f"did not answer ({type(exc).__name__}: {str(exc)[:160]}); feeds {users}")
        return
    rep.line(OK, name, f"answers (feeds {users})")


def _probes(cfg: Config, feeds: Sequence[str], seed_doi: Optional[str], probes: Probes, rep: Report,
            today: str) -> None:
    """One small request per service the feeds use."""
    asked = {FEED_SERVICE.get(f) for f in feeds}
    if "crossref" in asked:
        _probe("crossref", lambda: probes.crossref.get(f"{CROSSREF_API}/works", {"rows": "0"}), rep, feeds)
    if "openalex" in asked:
        _probe("openalex", lambda: probes.openalex.get(
            f"{OPENALEX_API}/works", {"filter": f"from_publication_date:{today}", "per-page": "1"}), rep, feeds)
    if "europepmc" in asked:
        _probe("europepmc", lambda: probes.europepmc.get(
            EUROPEPMC_SEARCH, {"query": "chromatography", "format": "json", "pageSize": "1"}), rep, feeds)
    if "semanticscholar" in asked:
        if seed_doi is None:
            rep.line(NOTE, "semanticscholar", "not probed: no seed DOI to ask about")
        else:
            # A seed's own DOI: Semantic Scholar is only ever sent seed DOIs.
            _probe("semanticscholar", lambda: probes.s2.get(f"{S2_GRAPH}/paper/DOI:{seed_doi}",
                                                            {"fields": "title"}), rep, feeds)
    extra = {FEED_EXTRA.get(f) for f in feeds}
    if "arxiv" in extra and probes.arxiv is not None:
        _probe("arxiv", lambda: probes.arxiv.get_text(ARXIV_API_URL, {"search_query": "all:chromatography",
                                                                      "max_results": "1"}), rep, feeds, WARN)
    if "pubmed" in extra and probes.pubmed is not None:
        _probe("pubmed", lambda: probes.pubmed.get(PUBMED_SEARCH, {"db": "pubmed", "term": "chromatography",
                                                                  "retmax": "1", "retmode": "json"}),
               rep, feeds, WARN)
    if "imap" in asked:
        if not cfg.scholar_imap_user:
            rep.line(NOTE, "imap", "scholar_alert is off (scholar_imap_user not set)")
        else:
            src = Source(cfg.scholar_imap_user, cfg.imap_host(cfg.scholar_imap_user),
                         tuple(cfg.imap_mailboxes(cfg.scholar_imap_user)))

            def login() -> None:
                try:
                    probes.imap(src)
                except AlertAccessError as exc:
                    raise RuntimeError(str(exc)) from None
            _probe("imap", login, rep, feeds)


def check_run(cfg: Config, items: Sequence[Dict[str, Any]], feeds: Sequence[str], window: Callable[
        [Optional[sqlite3.Connection]], Window], now: datetime, probes: Probes, out: Optional[TextIO]) -> int:
    """The check; `window` gives the window a real run would use (from the read-only store)."""
    rep = Report(out)
    say("discovery run --dry-run: a check; nothing is written, nothing is triaged", out)
    rep.line(OK, "config", "config.toml loads")
    try:
        lists = load_lists(lists_dir(cfg.data_dir))
        rep.line(OK, "watchlists", f"{len(lists.journals)} journals, {len(lists.authors)} authors, "
                                   f"{len(lists.queries)} queries")
    except ListError as exc:
        rep.line(FAIL, "watchlists", str(exc))
    _keys(cfg, feeds, probes, rep)
    _locks(cfg, rep)
    up = probes.zotero_up()      # asked once: Zotero can open or close between two asks
    rep.line(OK if up else FAIL, "zotero", "the local API answers" if up
             else "the local API does not answer: open Zotero (the real run opens it and waits)")
    pick = pick_recent(items, now.date())
    refs, total = reference_counts(items)
    conn = open_store_readonly(store_path(cfg.data_dir))
    try:
        current = _schema(conn, rep)
        _probes(cfg, feeds, pick.seeds[0].doi if pick.seeds else None, probes, rep, now.date().isoformat())
        if current and conn is not None:
            win = window(conn)
            due = due_now(cfg, conn)
            caps = caps_for(cfg, "triage")
            say("A real run would:", out)
            say(f"  window {win.start.isoformat()} to {win.end.isoformat()}; feeds {', '.join(feeds)}", out)
            say(f"  seeds: {len(pick.seeds)} journal articles with a DOI added in the last {SEED_DAYS} days "
                f"({pick.not_journal} not journal articles skipped); library {total:,} items, {refs:,} Reference",
                out)
            held = held_out(cfg, conn)
            run = f", in the explore run '{held['explore_run']}'" if held["explore_run"] else ""
            say(f"  due for weekly triage now: {'unknown' if due is None else f'{due:,}'}; held out of weekly "
                f"triage: {held['held']:,} ({held['above_bar']:,} above the bar in use{run})", out)
            say(f"  triage caps: 5-hour max {caps.five_hour_max:g}% ({caps.five_hour_source}), weekly max "
                f"{caps.weekly_max:g}% ({caps.weekly_source}), max wait {caps.max_wait_hours:g} h", out)
    finally:
        if conn is not None:
            conn.close()
    if rep.failed:
        alert(f"Check failed: {', '.join(rep.failed)}", out)
        return 1
    say("Check passed", out)
    return 0


def window_reader(overlap_days: int, today: Any, since: Any) -> Callable[[Optional[sqlite3.Connection]], Window]:
    from .run import window_for     # run.py imports the feeds; this module is imported by command.py
    return lambda conn: window_for(conn, today, overlap_days, since)


__all__ = ["FEED_SERVICE", "Probes", "check_run", "window_reader"]
