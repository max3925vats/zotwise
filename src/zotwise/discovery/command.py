"""`zotwise discovery ...`: the discovery subcommands and what each does.

- `status`: reads only (the Zotero snapshot, the embedding cache and the candidates store, each opened
  read-only, nothing created); no network call and no model load; status.py.
- `library-abstracts`: OpenAlex abstracts for library papers with a DOI and no Zotero abstract.
  Resumable; stops when the OpenAlex budget runs low. `enrich --refresh titles`: stored titles cleaned
  to plain text and their title keys recomputed, locally (title_refresh.py).
- `vectors`: embeds whatever library title-abstract and title-only vectors are missing.
- `run --collect-only [--feeds F,...] [--since DATE]`: fetch, store, mark `in_library`, enrich and score, print
  counts; no triage, no note, the window left where it is. `run --dry-run`: a check that writes nothing
  (check.py). `run --plan` lists the requests a run would make and sends none.
- `score [--no-enrich] [--report]`: enrich, embed and score every unscored weekly candidate (backlog, backfill and
  explore candidates are scored by their own commands).
- `topics [--recompute]`: the topic list with its counts, kept or dropped; plain, it reads the store read-only under
  no lock, and `--recompute` (OpenAlex) stores a new list under the discovery lock.
- `cuts`: for every staged cut, on or off, what it removes or would remove from the stored
  candidates. Reads only, like `status`.
- `enrich --refresh primary-topic | language`: OpenAlex primary topics, or languages, for stored
  candidates without one.
  Resumable; stops when the OpenAlex budget runs low.
- `run` (no `--dry-run` or `--collect-only`): under the library and discovery locks, waiting up to 2 hours for each: refresh the Zotero
  inventory, add the ticked papers to Zotero (adds/), labels sync, past notes, then the dry run's steps recorded as kind `run`, triage and the
  Sunday note; sunday.py.
- `labels sync`: refresh the inventory and write the labels; sunday.py.
- `triage`, `triage-trial`: triage/command.py.
- `ticks import`: ticks.py.
- `alerts fetch|parse|match|match-sample|rematch|sample-score|status|fixture`: alerts/command.py. They need no Zotero snapshot.
- `fit [--no-enrich]`: a manual learned fit and its report, under the library and discovery locks; fit/command.py.
- `feeds`: yield per feed and source, and pruning proposals; reads only; pruning.py.
- `preprints published [--limit N] [--dry-run] [--status]`: the one-time catch-up of published versions for stored
  preprints, under the discovery lock (network); preprints_command.py.
- `tidy [-n]`: store upkeep (retired scores, duplicate match records, old raw alerts, seen records), under both locks
  since it writes the embedding cache too; `-n` opens both read-only. A real `run` ends with it too. tidy.py.
- `compact`: VACUUM the store, then the embedding cache, under both locks, refused at once while either is held;
  compact.py.
"""

import argparse
import json
import logging
import sqlite3
import sys
import time
from datetime import datetime, timezone
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, Set, TextIO, Tuple

from . import args as discovery_args
from .. import sessions
from ..config import Config, ConfigError, load_config
from ..run_options import with_poll
from ..console import alert, is_verbose, run_console, run_id_for, say
from ..ingest.extract import Extractor, run_claude
from ..lock import BOTH, DISCOVERY, LOCK_WAIT_SECONDS, Held, LockHeld, held_by, lock_path, locks, run_locked, wanted_by
from ..exit_codes import EXIT_LOCK
from ..net.services import arxiv_client, crossref_client, europepmc_client, openalex_client, s2_client
from ..related.embeddings import EmbedderFactory
from .alerts.command import REFRESH_FIXTURES
from .alerts.match import TitleRule
from .alerts.matching import more_clients
from .backlog.command import Deps as BacklogDeps
from .backlog.command import backlog_command
from .ticks import ticks_command
from .adds.run import Deps as AddDeps
from .adds.run import add_ticked_command, ticks_step
from .backfill import backfill_command
from .bulk import bulk_import_lines, snapshot_collection_names
from .alerts.command import alerts_command
from .cutreport import centered_effect, cuts_lines
from .preprints import finder_for, look_up, new_below_bar, new_due, recheck_due
from .rescore import rescore
from .bars import learned_in_use
from ..net.hosts import format_crossref_429s
from .progress import Ticker
from .preprints_command import preprints_command
from .note_command import note_command
from .cuts import BY_STORED, CENTERED
from .feeds import AlertSource, Clients
from .library_oa import abstracts_due, ids_due, lookup
from .reference import CollectionError, from_inventory
from .budget_file import keep_saved
from .budget_file import status_line as budget_status_line
from .lists import ListError, lists_dir, load_lists
from .plan import plan
from .check import Probes, check_run, pubmed_client, window_reader
from ..zotero.api import ZoteroUnreachable
from ..zotero.api import http_fetch as zotero_http_fetch
from .fit.command import fit_command
from .fit.weekly import safe_learned_step as learned_step
from .pruning import proposal_count, report_lines as pruning_lines
from .prefilter import score_candidates, summary_lines
from .refresh import FIELDS, REFRESHABLE, refresh, summary_line
from .title_refresh import TITLES, refresh_titles
from .title_refresh import summary_lines as title_summary
from .refresh import due as refresh_due
from .report import report_lines, topic_names
from .findpapers_feed import LazyEngine
from .run import RUN, SeedFeeds, choose_feeds, drop_start_row, dry_run, start_row, tidy_after_run, window_for
from .compact import compact_command
from .tidy import tidy_command
from .store import open_store, open_store_readonly, store_path
from .status import status_lines
from .topics import topics_command
from .triage import triage_command, trial_command
from .sunday_usage import sunday_triage
from . import sunday
from .vectors import embed_library, library_matrices

logger = logging.getLogger(__name__)


def budget_line(cfg: Config) -> str:
    """The OpenAlex budget line: this process's own reading once it has called OpenAlex, else the reading a
    run saved today, worded as `discovery status` words it."""
    return budget_status_line(cfg.data_dir, cfg.openalex_api_key)


def _library_abstracts(cfg: Config, items: Sequence[Dict[str, Any]], out: Optional[TextIO]) -> int:
    now = datetime.now(timezone.utc)
    conn = open_store(store_path(cfg.data_dir))
    try:
        abstracts = abstracts_due(conn, items, now)
        ids = [d for d in ids_due(conn, items, now) if d not in set(abstracts)]
        say(f"discovery library-abstracts: {len(abstracts)} library papers with a DOI and no Zotero abstract to look "
            f"up, and {len(ids)} more for their OpenAlex ID", out)
        stats = lookup(openalex_client(cfg.openalex_api_key), conn, abstracts + ids, now,
                       "library abstracts (OpenAlex)")
        stored_ids = int(conn.execute("SELECT COUNT(*) FROM library_topics WHERE openalex_id IS NOT NULL")
                         .fetchone()[0])
    finally:
        conn.close()
    say(f"  requests {stats.requests}, abstracts found {stats.abstracts}, none in OpenAlex {stats.no_abstract}, "
        f"failed (still due) {stats.failed}", out)
    say(f"  library OpenAlex IDs stored: {stored_ids}", out)
    if stats.stopped:
        alert(f"Stopped: {stats.stopped}" + ("; run again after the reset" if stats.budget_stop else ""), out)
    say(budget_line(cfg), out)
    return 0 if not stats.stopped and not stats.failed else 1


def _vectors(cfg: Config, items: Sequence[Dict[str, Any]], out: Optional[TextIO]) -> int:
    try:
        stats = embed_library(cfg, items)
    except ValueError as exc:
        alert(str(exc), out)
        return 1
    say(f"discovery vectors: {stats.line()}", out)
    return 0


def _score(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
           factory: Optional[EmbedderFactory]) -> int:
    now = datetime.now(timezone.utc)
    conn = open_store(store_path(cfg.data_dir))
    try:
        client = None if args.no_enrich else openalex_client(cfg.openalex_api_key)
        say("discovery score" + (" (no enrichment)" if args.no_enrich else ""), out)
        stats = score_candidates(cfg, conn, items, client, now, factory)
        for line in summary_lines(stats):
            say(line, out)
        if args.report and stats.bar is not None:
            try:
                journals = {j.issns[0]: j.name for j in load_lists(lists_dir(cfg.data_dir)).journals if j.issns}
            except ListError as exc:
                journals = {}
                alert(f"watchlist unreadable, journals shown by ISSN: {exc}", out)
            removed: Dict[str, Set[int]] = {}
            for name in cfg.discovery_cuts:
                if name in BY_STORED:
                    removed[name] = set(stats.removal.removed.get(name, set()))
                elif name == CENTERED:
                    removed[name] = centered_effect(cfg, conn, items, set(stats.excluded), now).removed
            for line in report_lines(conn, library_matrices(cfg, items), stats.bar, items, topic_names(conn),
                                     journals, removed, stats.excluded):
                say(line, out)
    finally:
        conn.close()
    if not args.no_enrich:
        say(budget_line(cfg), out)
    return 1 if stats.enrich is not None and stats.enrich.stopped else 0


def cuts_command(cfg: Config, items: Sequence[Dict[str, Any]], out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("discovery cuts: no candidates store yet (`discovery run --collect-only` creates it)", out)
        return 1
    try:
        say("discovery cuts: from the stored candidates; nothing is changed", out)
        for line in cuts_lines(cfg, conn, items, datetime.now(timezone.utc)):
            say(line, out)
    finally:
        conn.close()
    return 0


def _alert_source(cfg: Config) -> AlertSource:
    """The weekly alerts account with the host and mailboxes config names for it."""
    user = cfg.scholar_imap_user
    return AlertSource(cfg.data_dir, user, host=cfg.imap_host(user) if user else "imap.gmail.com",
                       mailboxes=cfg.imap_mailboxes(user) if user else (), rule=TitleRule.from_config(cfg),
                       more=more_clients(cfg.alert_page_hosts, cfg.arxiv_mailto))


def _refresh(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    if args.refresh is None or args.refresh == REFRESH_FIXTURES:
        alert(f"discovery enrich: say what to refresh, --refresh {' | '.join((*REFRESHABLE, TITLES))}", out)
        return 2
    if args.refresh == TITLES:
        # Local: the stored titles cleaned in place (title_refresh.py), no network.
        conn = open_store(store_path(cfg.data_dir))
        try:
            for line in title_summary(refresh_titles(conn), is_verbose()):
                say(line, out)
        finally:
            conn.close()
        return 0
    conn = open_store(store_path(cfg.data_dir))
    try:
        say(f"discovery enrich --refresh {args.refresh}: {len(refresh_due(conn, args.refresh))} candidates with a "
            f"DOI and no {FIELDS[args.refresh].label}", out)
        stats = refresh(openalex_client(cfg.openalex_api_key), conn, args.refresh)
    finally:
        conn.close()
    say(summary_line(stats, args.refresh), out)
    if stats.stopped:
        alert(f"Stopped: {stats.stopped}" + ("; run again after the reset" if stats.budget_stop else ""), out)
    say(budget_line(cfg), out)
    return 0 if not stats.stopped and not stats.failed else 1


def _topics_list(cfg: Config, out: Optional[TextIO]) -> int:
    """Plain `discovery topics`: prints the stored list from the store opened read-only, under no lock, so a chat
    may run it while a run holds the lock."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("No topic list stored yet; run `discovery topics --recompute`", out)
        return 1
    try:
        # No request is made without --recompute; the client is only the command's signature.
        return topics_command(openalex_client(cfg.openalex_api_key), conn, [], datetime.now(timezone.utc), False,
                              out, frozenset(cfg.topic_exclude))
    finally:
        conn.close()


def _topics(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`discovery topics --recompute`: asks OpenAlex and stores a new list, under the discovery lock."""
    now = datetime.now(timezone.utc)
    conn = open_store(store_path(cfg.data_dir))
    try:
        code = topics_command(openalex_client(cfg.openalex_api_key), conn, items, now, args.recompute, out,
                              frozenset(cfg.topic_exclude))
    finally:
        conn.close()
    if args.recompute:
        say(budget_line(cfg), out)
    return code


def _seed_feeds(cfg: Config) -> SeedFeeds:
    """The citation and findpapers feeds' settings: the overlap, and the Engine (built on first use) with the
    Semantic Scholar key only (no email, no proxy)."""
    return SeedFeeds(overlap_days=cfg.discovery_overlap_days, engine=LazyEngine(cfg.s2_api_key or None, contact=cfg.arxiv_mailto))


def _run(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
         factory: Optional[EmbedderFactory] = None, extractor: Extractor = run_claude,
         client_factory: Optional[Any] = None, pause: Optional[Callable[[float], None]] = None) -> int:
    lists = load_lists(lists_dir(cfg.data_dir))
    feeds = choose_feeds(cfg.discovery_feeds, args.feeds)
    now = datetime.now(timezone.utc)
    path = store_path(cfg.data_dir)
    if args.plan:
        conn = open_store_readonly(path)
        try:
            return plan(conn, lists, feeds, items, window_for(conn, now.date(), cfg.discovery_overlap_days,
                                                              args.since), now, out, cfg.discovery_cuts,
                        frozenset(cfg.topic_exclude), cfg.discovery_overlap_days, args.since is not None)
        finally:
            if conn is not None:
                conn.close()
    conn = open_store(path)
    try:
        clients = Clients(crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key),
                          europepmc_client(), s2_client(cfg.s2_api_key))
        window = window_for(conn, now.date(), cfg.discovery_overlap_days, args.since)
        bulk = bulk_import_lines(items, snapshot_collection_names(cfg.zotero_out_dir / "inventory.json"),
                                 now.date(), cfg.discovery_bulk_import_warn)

        learned: Dict[str, Any] = {}
        published: Dict[str, Any] = {}

        def scorer(c: Any) -> Any:
            try:
                stats = score_candidates(cfg, c, items, clients.openalex, now, factory)
            except ValueError as exc:
                return None, [f"Scoring skipped: {exc}"], frozenset()
            assert stats.bar is not None
            version, lines = stats.bar.model_version, summary_lines(stats)
            in_use = None
            if not args.collect_only:
                # A real run fits the learned score and follows the version in use.
                step = learned_step(cfg, c, items, clients.openalex, now, factory, stats.bar, stats.excluded,
                                    args.run_id)
                learned.update(step.counts())
                version, lines = step.version, lines + [step.line, *step.notes]
                in_use = learned_in_use(c, cfg) if step.version != stats.bar.model_version else None
            # Published versions after scoring, for the preprints above the bar under the score in use.
            lines += _preprint_step(cfg, c, items, args.run_id, now, stats.excluded, not args.collect_only,
                                    published, version)
            again = rescore(cfg, c, items, clients.openalex, now, factory, published.pop("_touched", []),
                            stats.bar, in_use, stats.excluded)
            if again:
                lines.append(f"Scored again after the published-version lookup: {again}")
            return version, lines, stats.excluded

        if args.collect_only:
            code = dry_run(conn, clients, lists, feeds, items, window, args.run_id, now,
                           lambda: budget_line(cfg), out, scorer, cfg.discovery_cuts,
                           exclude=frozenset(cfg.topic_exclude), alerts=_alert_source(cfg),
                           s2_key=bool(cfg.s2_api_key), seed=_seed_feeds(cfg), bulk=bulk,
                           since_given=args.since is not None)
            if published:
                sunday.record_counts(conn, args.run_id, {"preprints": published})
            return code
        before = sunday.before_feeds(cfg, conn, items, now, out)
        code = dry_run(conn, clients, lists, feeds, items, window, args.run_id, now,
                       lambda: budget_line(cfg), out, scorer, cfg.discovery_cuts, kind=RUN,
                       exclude=frozenset(cfg.topic_exclude), alerts=_alert_source(cfg),
                       s2_key=bool(cfg.s2_api_key), seed=_seed_feeds(cfg), bulk=bulk,
                           since_given=args.since is not None)
        # The score in use and the pruning proposals, for the note's footer.
        proposals = proposal_count(conn)
        say(f"Feed pruning: {proposals} proposals (discovery feeds)", out)
        sunday.record_counts(conn, args.run_id, {**({"learned": learned} if learned else {}),
                                                 **({"preprints": published} if published else {}),
                                                 "feed_pruning": {"proposals": proposals}})
        # Triage within [usage.triage]. The scheduled run waits out the 5-hour window and skips at the weekly
        # cap; a run by hand stops at either with exit 3 and leaves triage and the note for later.
        tri = sunday_triage(cfg, conn, items, args.run_id, out, extractor, client_factory,
                            version=learned.get("version"), wait=bool(getattr(args, "scheduled", False)),
                            sleep=pause or time.sleep)
        if tri.hand_stop:
            # No note, and after a lock give-up no lock either: no tidy.
            return sunday.hand_stop(cfg, conn, args.run_id, before, tri.code, tri.stopped, out)
        # The store upkeep runs after the note, still under both locks; it never changes the run's exit.
        return sunday.after_triage(cfg, conn, args.run_id, now, before, code, tri.code, tri.stopped, out,
                                   skipped=tri.skipped,
                                   after_note=lambda: tidy_after_run(cfg, conn, items, args.run_id, out))
    finally:
        conn.close()


def _check(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: TextIO) -> int:
    """`discovery run --dry-run`: check.py. No run log: it writes nothing at all."""
    try:
        feeds = choose_feeds(cfg.discovery_feeds, args.feeds)
    except ValueError as exc:
        alert(str(exc), out)
        return 2
    now = datetime.now(timezone.utc)
    probes = check_probes(cfg)
    return check_run(cfg, items, feeds, window_reader(cfg.discovery_overlap_days, now.date(), args.since), now,
                     probes, out)


def check_probes(cfg: Config) -> Probes:
    """The live probes (tests replace this)."""
    def zotero_up() -> bool:
        if not cfg.zotero_api:
            return False
        try:
            zotero_http_fetch(cfg.zotero_api.rstrip("/") + "/items/top?format=json&limit=1")
            return True
        except ZoteroUnreachable:
            return False
    return Probes(crossref_client(cfg.crossref_mailto), openalex_client(cfg.openalex_api_key), europepmc_client(),
                  s2_client(cfg.s2_api_key), zotero_up=zotero_up, arxiv=arxiv_client(cfg.arxiv_mailto),
                  pubmed=pubmed_client())


COLLECT_HOLDER = "discovery run --collect-only"


def _collect_busy(cfg: Config) -> Optional[str]:
    """Another collect-only run waiting for or holding a lock, so this one need not start."""
    for domain in BOTH:
        for who in (wanted_by(cfg.data_dir, domain), held_by(lock_path(cfg.data_dir, domain))):
            if who and COLLECT_HOLDER in who:
                return who.strip()
    return None


def collect_only(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                 factory: Optional[EmbedderFactory]) -> int:
    """`discovery run --collect-only`: writes the store and the embedding cache (a library file), so it takes both
    locks. A held lock (the weekly ingest, a real run, explore triage) is waited for, up to
    discovery_collect_wait_hours, rather than skipped; still held then, it gives up quietly for the night. Never two
    at once: when another collect-only run is waiting or running, this one stops at once."""
    busy = _collect_busy(cfg)
    if busy:
        say(f"collect only: another collect-only run is waiting or running ({busy}); this one stops", out)
        return 0
    try:
        with locks(cfg.data_dir, BOTH, f"{COLLECT_HOLDER} {args.run_id}", lambda m: say(m, out),
                   wait=int(cfg.discovery_collect_wait_hours * 3600)):
            return _run(cfg, items, args, out, factory)
    except LockHeld as exc:
        say(f"collect only: gave up for now: {exc}", out)
        return 0


def _preprint_step(cfg: Config, conn: sqlite3.Connection, items: Sequence[Dict[str, Any]], run_id: str,
                   now: datetime, skip: AbstractSet[int], recheck: bool, counts: Dict[str, Any],
                   version: Optional[str] = None) -> List[str]:
    """After scoring: the preprints this run first saw looked up for a published version, those above the bar
    under `version` (the score in use) or in the library; then, in a real run (`recheck`), the monthly recheck.
    Their counts go into `counts` for the run's row, and the candidates the lookups created or merged into into
    `counts["_touched"]`, to be scored again."""
    finder = finder_for(cfg)
    stamp = lambda: datetime.now(timezone.utc)      # noqa: E731
    due = new_due(conn, run_id, skip, version)
    ticker = Ticker("preprints", "looked up", len(due))
    new = look_up(conn, finder, due, items, stamp, tick=ticker.tick)
    new.below_bar = new_below_bar(conn, run_id, skip, version)
    say(ticker.done_line() + f"; {format_crossref_429s()}")
    counts["new"] = new.counts()
    counts["_touched"] = list(new.published)
    lines = new.lines("Preprints first seen this run")
    if not recheck:
        return lines
    if new.stopped:
        return lines + ["Preprint recheck skipped: the lookup above stopped early"]
    rows = recheck_due(conn, now, cfg.preprint_recheck_days, cfg.preprint_recheck_years, cfg.preprint_recheck_per_run,
                       skip, version)
    ticker = Ticker("preprint recheck", "looked up", len(rows))
    again = look_up(conn, finder, rows, items, stamp, tick=ticker.tick)
    say(ticker.done_line())
    counts["recheck"] = again.counts()
    counts["_touched"] += again.published
    return lines + again.lines(f"Preprints rechecked (last looked up over {cfg.preprint_recheck_days} days ago)")


def _start_row(cfg: Config, run_id: str, drop: bool) -> None:
    conn = open_store(store_path(cfg.data_dir))
    try:
        if drop:
            drop_start_row(conn, run_id)
        else:
            start_row(conn, run_id, datetime.now(timezone.utc))
    finally:
        conn.close()


def _real_run(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
              factory: Optional[EmbedderFactory], extractor: Extractor, client_factory: Optional[Any]) -> int:
    """`discovery run` without --dry-run: the whole run under the library and discovery locks, each waited for up to
    2 hours (so up to 4 for the two); the inventory is read afresh first, so labels see today's saves."""
    held = Held(cfg.data_dir, BOTH, f"discovery run {args.run_id}", lambda m: say(m, out))

    def pause(seconds: float) -> None:
        # The scheduled run's wait for the 5-hour window comes between triage sessions, so nothing is half-written:
        # it holds no lock while it waits, and takes both again (waiting, as at its start) before going on.
        say("Both locks are let go while waiting; they are taken again before triage goes on", out)
        held.wait_unlocked(seconds, wait=LOCK_WAIT_SECONDS)

    try:
        held.take(wait=LOCK_WAIT_SECONDS)
        try:
            # The run's row first, so a run that dies from here on reads as stopped before its feeds finished.
            _start_row(cfg, args.run_id, drop=False)
            try:
                items = sunday.refresh_inventory(cfg)
            except sunday.InventoryError as exc:
                # Zotero did not answer, or the library could not be read: nothing ran and nothing is written, as
                # when the locks are not to be had, so the run leaves no row.
                _start_row(cfg, args.run_id, drop=True)
                alert(str(exc), out)
                return exc.code
            # Ticked papers first: what is added is in Zotero before anything else reads the library.
            try:
                ticks_step(cfg, items, out, add_deps())
            except (OSError, ValueError, sqlite3.Error) as exc:
                # A note that cannot be read or rewritten (or a store hiccup) costs only this run's adds: what was
                # not marked waits for the next run, and the run itself goes on.
                alert(f"Ticked papers: not finished ({exc}); the rest wait for the next run", out)
            return _run(cfg, items, args, out, factory, extractor, client_factory, pause=pause)
        finally:
            held.release()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _alerts(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`discovery alerts ...`: status, `rematch --status` and sample-score read only; fixture and review-sheet write
    only their own file (a scrubbed fixture, the sheet). None of them keeps a run log; the others log like any
    run."""
    if args.what in ("status", "fixture", "sample-score", "review-sheet", None) or (
            args.what == "rematch" and getattr(args, "rematch_status", False)):
        return alerts_command(cfg, args, out or sys.stdout)
    args.run_id = run_id_for(f"discovery-alerts-{args.what}")
    with run_console(cfg.data_dir, args.run_id, out) as con:
        return alerts_command(cfg, args, con.out)


def _backlog(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
             deps: BacklogDeps) -> int:
    """`discovery backlog ...`: status reads only and keeps no run log; the others log like any run."""
    if args.what in ("status", None):
        return backlog_command(cfg, items, args, out or sys.stdout, deps)
    args.run_id = run_id_for(f"discovery-backlog-{args.what}")
    with run_console(cfg.data_dir, args.run_id, out) as con:
        return backlog_command(cfg, items, args, con.out, deps)


def _backfill(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
              deps: BacklogDeps) -> int:
    """`discovery backfill ...`: status reads only and keeps no run log; the others log like any run."""
    if args.what in ("status", None):
        return backfill_command(cfg, items, args, out or sys.stdout, deps)
    args.run_id = run_id_for(f"discovery-backfill-{args.what}")
    with run_console(cfg.data_dir, args.run_id, out) as con:
        return backfill_command(cfg, items, args, con.out, deps)


def _explore(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
             factory: Optional[EmbedderFactory], extractor: Extractor, client_factory: Optional[Any]) -> int:
    """`discovery explore ...`: list and show read only and keep no run log; the others log like any run."""
    from .explore.command import explore_command      # imported late: explore imports from this package
    budget = lambda: budget_line(cfg)      # noqa: E731
    if args.what in ("list", "show") or (args.what == "migrate" and args.dry_run):
        return explore_command(cfg, items, args, out or sys.stdout, factory, budget, extractor, client_factory)
    args.run_id = run_id_for(f"discovery-explore{'-' + args.what if args.what else ''}")
    with run_console(cfg.data_dir, args.run_id, out) as con:
        return explore_command(cfg, items, args, con.out, factory, budget, extractor, client_factory)


def _feeds(cfg: Config, out: TextIO) -> int:
    """`discovery feeds`: reads only, like `status`."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    try:
        out.write("\n".join(["discovery feeds", *pruning_lines(conn)]) + "\n")
    finally:
        if conn is not None:
            conn.close()
    return 0


def _parse(argv: List[str]) -> argparse.Namespace:
    return discovery_args.parse(argv)


def _inventory(cfg: Config) -> Optional[List[Dict[str, Any]]]:
    """The snapshot's items, the Reference ones flagged (reference.py); None, with one error line, when it cannot be
    read or a Reference collection name is unknown or ambiguous."""
    path = cfg.zotero_out_dir / "inventory.json"
    try:
        inventory = json.loads(path.read_text(encoding="utf-8"))
        inventory["items"]
    except (OSError, KeyError, TypeError, json.JSONDecodeError) as exc:
        logger.error("Zotero snapshot unreadable, run `zotwise zotero inventory` first: %s", exc)
        return None
    try:
        return from_inventory(cfg.discovery_reference_collections, inventory)
    except CollectionError as exc:
        logger.error("discovery_reference_collections: %s", exc)
        return None


def _unlocked_writer(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                     factory: Optional[EmbedderFactory]) -> Optional[Tuple[Sequence[str], Callable[[], int]]]:
    """The locks and the body of an action that locks only what it writes, or None for any other action.
    `vectors` and `score` write the embedding cache, a library file, so they take both locks."""
    bodies: Dict[str, Tuple[Sequence[str], Callable[[], int]]] = {
        "library-abstracts": ((DISCOVERY,), lambda: _library_abstracts(cfg, items, out)),
        "vectors": (BOTH, lambda: _vectors(cfg, items, out)),
        "score": (BOTH, lambda: _score(cfg, items, args, out, factory)),
        "enrich": ((DISCOVERY,), lambda: _refresh(cfg, args, out)),
        # The tidy writes the store and the embedding cache, so it takes both locks. Its dry run takes none (a lock
        # taken is a line in the lock history, and a dry run writes nothing) but refuses while either is held, so it
        # never reads a store a run is halfway through rewriting.
        "tidy": (() if args.dry_run else BOTH, lambda: _tidy(cfg, items, args.dry_run, out)),
    }
    if args.action == "topics" and args.recompute:
        return (DISCOVERY,), lambda: _topics(cfg, items, args, out)
    if args.action == "preprints":
        # The catch-up takes the discovery lock itself (its --status and --dry-run only read).
        return None
    return bodies.get(args.action)


def _tidy(cfg: Config, items: Sequence[Dict[str, Any]], dry_run: bool, out: Optional[TextIO]) -> int:
    if dry_run:
        for domain in BOTH:
            holder = held_by(lock_path(cfg.data_dir, domain))
            if holder is not None:
                alert(f"discovery tidy --dry-run: the {domain} lock is held ({holder}); run it again when that run "
                      "has finished", out)
                return EXIT_LOCK
    return tidy_command(cfg, items, dry_run, datetime.now(timezone.utc), out)


def add_deps() -> AddDeps:
    """What the tick step reaches outside with; tests replace it."""
    return AddDeps()


def discovery_main(argv: List[str], out: Optional[TextIO] = None, factory: Optional[EmbedderFactory] = None,
                   extractor: Extractor = run_claude, client_factory: Optional[Any] = None) -> int:
    """`factory` None loads the real embedding model, `extractor` runs `claude`, `client_factory` None reads the
    Anthropic key from the Keychain; tests pass fakes."""
    args = _parse(argv)
    if args.parse_only:
        return 0
    if args.action in ("status", "cuts", "feeds"):
        logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    cfg = with_poll(cfg, args)
    if args.action == "run" and args.dry_run and (args.collect_only or args.plan):
        logger.error("discovery run: --dry-run is a check on its own; leave out --collect-only and --plan")
        return 2
    if args.action not in ("status", "cuts", "feeds") and not (args.action == "run" and (args.plan or args.dry_run)):
        # Whatever calls OpenAlex leaves its last budget reading for `status`; the read-only actions write nothing.
        keep_saved(cfg.data_dir)
    sessions.configure(sessions.settings_for(cfg, "triage", args.workers, args.five_hour_max, args.weekly_max))
    if args.action == "alerts":
        return _alerts(cfg, args, out)
    if args.action == "feeds":
        return _feeds(cfg, out or sys.stdout)
    if args.action == "ticks":
        args.run_id = run_id_for("discovery-ticks")
        with run_console(cfg.data_dir, args.run_id, out) as con:
            return ticks_command(cfg.data_dir, args, args.run_id, con.out)
    if args.action == "add-ticked":
        args.run_id = run_id_for("discovery-add-ticked")
        with run_console(cfg.data_dir, args.run_id, out) as con:
            return add_ticked_command(cfg, args.dry_run, args.run_id, con.out, add_deps(), args.tick_list, args.yes,
                                      args.lock_wait)
    if args.action == "note":
        args.run_id = run_id_for("discovery-note")
        with run_console(cfg.data_dir, args.run_id, out) as con:
            return note_command(cfg, args.dry_run, args.run_id, con.out)
    if args.action == "compact":
        # Needs no Zotero snapshot. Never waits for a lock: a compact rewrites whole files, so it runs only when
        # nothing else holds either.
        args.run_id = run_id_for("discovery-compact")
        with run_console(cfg.data_dir, args.run_id, out) as con:
            return run_locked(cfg.data_dir, BOTH, f"discovery compact {args.run_id}",
                              lambda: compact_command(cfg, con.out), lambda m: alert(m, con.out))
    items = _inventory(cfg)
    if items is None:
        return 1
    if args.action == "status":
        (out or sys.stdout).write("\n".join(["discovery status", *status_lines(cfg, items)]) + "\n")
        return 0
    if args.action == "cuts":
        return cuts_command(cfg, items, out or sys.stdout)
    if args.action == "topics" and not args.recompute:
        # Prints the stored list and reads only, as status does: no run log.
        return _topics_list(cfg, out)
    if args.action == "backlog":
        return _backlog(cfg, items, args, out, BacklogDeps(factory, extractor, client_factory))
    if args.action == "backfill":
        return _backfill(cfg, items, args, out, BacklogDeps(factory, extractor, client_factory))
    if args.action == "explore":
        return _explore(cfg, items, args, out, factory, extractor, client_factory)
    if args.action == "run" and args.dry_run:
        return _check(cfg, items, args, out or sys.stdout)
    if args.action == "triage-trial" and args.variant and args.left:
        # Reads only, as `backlog status` does (the unattended script's check calls it): no run log.
        return trial_command(cfg, items, args, out or sys.stdout, extractor, client_factory)
    name = "discovery-" + ("plan" if args.action == "run" and args.plan else
                           "collect" if args.action == "run" and args.collect_only else args.action)
    args.run_id = run_id_for(name)
    # A plan sends nothing and writes nothing, its log included.
    with run_console(None if args.plan else cfg.data_dir, args.run_id, out) as con:
        try:
            writer = _unlocked_writer(cfg, items, args, con.out, factory)
            if writer is not None:
                # Each takes the locks of what it writes.
                domains, body = writer
                code = run_locked(cfg.data_dir, domains, f"discovery {args.action} {args.run_id}", body,
                                  lambda m: alert(m, con.out))
            elif args.action == "preprints":
                code = preprints_command(cfg, items, args, con.out, lambda: budget_line(cfg))
            elif args.action == "triage":
                code = triage_command(cfg, items, args, con.out, extractor, client_factory)
            elif args.action == "labels" and args.what != "sync":
                alert("discovery labels: the only action is `labels sync`", con.out)
                code = 2
            elif args.action == "labels":
                code = sunday.labels_command(cfg, args.run_id, con.out)
            elif args.action == "fit":
                client = None if args.no_enrich else openalex_client(cfg.openalex_api_key)
                code = fit_command(cfg, items, client, args.run_id, con.out, factory)
                if client is not None:
                    say(budget_line(cfg), con.out)
            elif args.action == "triage-trial":
                code = trial_command(cfg, items, args, con.out, extractor, client_factory)
            elif args.action == "run" and not (args.collect_only or args.plan):
                code = _real_run(cfg, items, args, con.out, factory, extractor, client_factory)
            elif args.action == "run" and args.collect_only and not args.plan:
                code = collect_only(cfg, items, args, con.out, factory)
            else:
                code = _run(cfg, items, args, con.out, factory)
        except (ListError, ValueError) as exc:
            alert(str(exc), con.out)
            code = 1
    return code
