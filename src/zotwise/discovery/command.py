"""`zotwise discovery ...`: the discovery subcommands and what each does.

- `status`: reads only (the Zotero snapshot, the embedding cache and the candidates store, each opened
  read-only, nothing created); no network call and no model load.
- `library-abstracts`: OpenAlex abstracts for library papers with a DOI and no Zotero abstract.
  Resumable; stops when the OpenAlex budget runs low. `enrich --refresh titles`: stored titles cleaned
  to plain text and their title keys recomputed, locally (title_refresh.py).
- `vectors`: embeds whatever library title-abstract and title-only vectors are missing.
- `run --collect-only [--feeds F,...] [--since DATE]`: fetch, store, mark `in_library`, enrich and score, print
  counts; no triage, no note, the window left where it is. `run --dry-run`: a check that writes nothing
  (check.py). `run --plan` lists the requests a run would make and sends none.
- `score [--no-enrich] [--report]`: enrich, embed and score every unscored candidate.
- `topics [--recompute]`: the topic list with its counts, kept or dropped.
- `cuts`: for every staged cut, on or off, what it removes or would remove from the stored
  candidates. Reads only, like `status`.
- `enrich --refresh primary-topic | language`: OpenAlex primary topics, or languages, for stored
  candidates without one.
  Resumable; stops when the OpenAlex budget runs low.
- `run` (no `--dry-run` or `--collect-only`): under the library and discovery locks, waiting up to 2 hours for it: refresh the Zotero
  inventory, labels sync, past notes, then the dry run's steps recorded as kind `run`, triage and the
  Sunday note; sunday.py.
- `labels sync`: refresh the inventory and write the labels; sunday.py.
- `triage`, `triage-trial`: triage/command.py.
- `ticks import`: ticks.py.
- `alerts fetch|parse|match|match-sample|rematch|sample-score|status|fixture`: alerts/command.py. They need no Zotero snapshot.
- `fit [--no-enrich]`: a manual learned fit and its report, under the library and discovery locks; fit/command.py.
- `feeds`: yield per feed and source, and pruning proposals; reads only; pruning.py.
- `preprints published [--limit N] [--dry-run] [--status]`: the one-time catch-up of published versions for stored
  preprints, under the discovery lock (network); preprints_command.py.
"""

import argparse
import json
import logging
import sqlite3
import sys
from datetime import date, datetime, timezone
from typing import AbstractSet, Any, Callable, Dict, List, Optional, Sequence, Set, TextIO, Tuple

from . import args as discovery_args
from .. import sessions
from ..config import Config, ConfigError, load_config
from ..run_options import with_poll
from ..console import alert, is_verbose, run_console, run_id_for, say
from ..ingest.extract import Extractor, run_claude
from ..lock import BOTH, DISCOVERY, LOCK_WAIT_SECONDS, LockHeld, held_by, lock_path, locks, run_locked, wanted_by
from ..net.hosts import OPENALEX_WITH_KEY, host
from ..net.services import crossref_client, europepmc_client, openalex_client, s2_client
from ..related.embeddings import EmbedderFactory
from .alerts.command import REFRESH_FIXTURES
from .alerts.match import TitleRule
from .alerts.matching import more_clients
from .backlog.command import Deps as BacklogDeps
from .backlog.command import backlog_command
from .ticks import ticks_command
from .adds import add_counts
from .adds.run import Deps as AddDeps
from .adds.run import add_ticked_command, ticks_step
from .backfill import backfill_command
from .bulk import bulk_import_lines, snapshot_collection_names
from .backfill.command import candidate_counts as backfill_counts
from .alerts.command import alerts_command
from .alerts.command import status_line as alerts_status_line
from .cutreport import centered_effect, cuts_lines
from .preprints import finder_for, look_up, new_below_bar, new_due, recheck_due
from .rescore import rescore
from .bars import active_model, learned_in_use
from ..net.hosts import format_crossref_429s
from .progress import Ticker
from .preprints_command import preprints_command
from .note_command import note_command
from .cuts import alerts_feed_on, BY_STORED, CENTERED, excluded, on_line
from .feeds import AlertSource, Clients
from .library_oa import abstracts_due, ids_due, lookup
from .lookback import status_line as lookback_status
from .reference import REFERENCE, CollectionError, from_inventory, learning, reference_line
from .budget_file import keep_saved
from .budget_file import status_line as budget_status_line
from .queue import due_line
from .lists import ListError, lists_dir, load_lists
from .plan import plan
from .check import Probes, check_run, window_reader
from ..zotero.api import ZoteroUnreachable
from ..zotero.api import http_fetch as zotero_http_fetch
from .bars import current_bar
from .fit.command import fit_command, status_lines as fit_status_lines
from .fit.weekly import safe_learned_step as learned_step
from .pruning import proposal_count, report_lines as pruning_lines
from .prefilter import score_candidates, summary_lines
from .refresh import FIELDS, REFRESHABLE, refresh, summary_line
from .title_refresh import TITLES, refresh_titles
from .title_refresh import summary_lines as title_summary
from .refresh import due as refresh_due
from .report import report_lines, topic_names
from .findpapers_feed import LazyEngine
from .run import RUN, SeedFeeds, choose_feeds, dry_run, window_for
from .store import backlog_only, candidate_count, open_store, open_store_readonly, store_path
from .topics import topics_command
from .triage.apikey import expiry_warning
from .triage import triage_command, trial_command
from .sunday_usage import sunday_triage
from . import sunday
from .vectors import OPENALEX, ZOTERO, PaperText, embed_library, library_matrices, library_texts, vector_counts

logger = logging.getLogger(__name__)
EXIT_LOCK = 4          # the library or discovery lock was still held after the 2-hour wait


def budget_line(api_key: Optional[str]) -> str:
    """OpenAlex's budget is known only from a response in this process, so a status run never knows it."""
    if not api_key:
        return "OpenAlex budget left today: unknown (no openalex_api_key in config.toml; add one)"
    budget = host(OPENALEX_WITH_KEY).budget
    if budget.remaining is None or not budget.limit:
        return "OpenAlex budget left today: unknown until a call is made"
    return f"OpenAlex budget left today: {budget.remaining:g} of {budget.limit:g}"


def _candidate_lines(conn: Any, cfg: Config) -> List[str]:
    if conn is None:
        return [on_line(cfg.discovery_cuts)]
    by_feed = dict(conn.execute("SELECT feed, COUNT(DISTINCT cand_id) FROM sightings GROUP BY feed").fetchall())
    in_lib = int(conn.execute("SELECT COUNT(*) FROM candidates WHERE in_library = 1").fetchone()[0])
    lines = [f"  in the library: {in_lib}, not in the library: {candidate_count(conn) - in_lib}"]
    if by_feed:
        lines.append("  by feed: " + ", ".join(f"{f} {by_feed[f]}" for f in sorted(by_feed)))
    removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude), alerts_feed_on(cfg))
    gone = removal.union(cfg.discovery_cuts)
    lines.append(on_line(cfg.discovery_cuts))
    counted = [f"{n} {len(removal.removed[n])}" for n in cfg.discovery_cuts if n in removal.removed]
    if counted:
        # Retired candidates are counted here, as is what each other cut removes.
        lines.append("  removed (not scored or triaged): " + ", ".join(counted) + f"; {len(gone)} in all")
    if cfg.topic_exclude and "retired" in removal.removed:
        lines.append(f"  retired because their topics are in topic_exclude ({', '.join(cfg.topic_exclude)}): "
                     f"{len(removal.by_exclusion)}")
    lines.extend(f"  {n}" for n in removal.notes)
    return lines + _score_lines(conn, candidate_count(conn) - in_lib - len(gone), gone, CENTERED in cfg.discovery_cuts)


def _score_lines(conn: Any, outside: int, gone: Set[int], centered: bool) -> List[str]:
    """The current model (the newest stored bar), its bars, and candidates scored, above it and unscored,
    leaving out candidates a cut that is on removes."""
    bar = current_bar(conn, centered)
    if bar is None:
        return ["Model: none yet (run `discovery score`)"]
    rows = conn.execute("SELECT s.cand_id, s.above_bar FROM scores s JOIN candidates c USING (cand_id) "
                        "WHERE s.model_version = ? AND c.in_library = 0", (bar.model_version,)).fetchall()
    kept = [int(r[1] or 0) for r in rows if int(r[0]) not in gone]
    scored, above = len(kept), sum(kept)
    fmt = lambda v: "-" if v is None else f"{v:.4f}"   # noqa: E731
    return [f"Model {bar.model_version}: bar title and abstract {fmt(bar.title_abstract)}, title only "
            f"{fmt(bar.title_only)}",
            f"  candidates scored {scored}, above the bar {above}, unscored {outside - int(scored)}"]


def _explore_status(cfg: Config, conn: sqlite3.Connection) -> List[str]:
    """Explore runs with papers above the bar still to triage, when any."""
    from .explore.report import waiting_line
    from .explore.tables import has_tables
    if not has_tables(conn):
        return []
    bar = active_model(conn, cfg)
    line = waiting_line(conn, bar.model_version if bar else None)
    return [line] if line else []


def backlog_status_line(conn: Optional[sqlite3.Connection]) -> str:
    """Backlog-only candidates (left alone by the weekly run), how many are scored and triaged."""
    if conn is None:
        return "Backlog candidates: none"
    try:
        ids = backlog_only(conn)
        scored = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM scores")}
        triaged = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM triage")}
    except sqlite3.OperationalError:
        return "Backlog candidates: none"     # a read-only store from before these tables
    return (f"Backlog candidates (not in the weekly run): {len(ids)}, scored {len(ids & scored)}, "
            f"triaged {len(ids & triaged)}")


def backfill_status_line(conn: Optional[sqlite3.Connection]) -> str:
    """Backfill-only candidates not in the library, how many are scored and triaged."""
    if conn is None:
        return "Backfill candidates: none"
    try:
        n, scored, triaged = backfill_counts(conn)
    except sqlite3.OperationalError:
        return "Backfill candidates: none"    # a read-only store from before these tables
    return f"Backfill candidates (not in the weekly run): {n}, scored {scored}, triaged {triaged}"


def _adds_line(cfg: Config, conn: Optional[sqlite3.Connection]) -> str:
    """The tick step's setting and what it has done."""
    if not cfg.discovery_add_collection:
        return "Ticked papers: off (discovery_add_collection is empty)"
    done = add_counts(conn) if conn is not None else {}
    return (f'Ticked papers: added to "{cfg.discovery_add_collection}"; {done.get("added", 0)} added so far, '
            f'{done.get("already", 0)} were in Zotero already')


def status_lines(cfg: Config, items: Sequence[Dict[str, Any]], today: Optional[date] = None) -> List[str]:
    texts: List[PaperText] = library_texts(cfg, items)
    with_abstract = [t for t in texts if t.title_abstract]
    by_source = {s: sum(1 for t in with_abstract if t.abstract_source == s) for s in (ZOTERO, OPENALEX)}
    # library_texts leaves out Reference papers and items without a title: two different reasons, counted apart.
    reference = sum(1 for i in items if i.get(REFERENCE))
    untitled = len(learning(items)) - len(texts)
    lines = [f"Library papers used by discovery: {len(texts)} ({reference} Reference paper"
             f"{'s' if reference != 1 else ''} left out; {untitled} without a title)",
             f"  with an abstract: {len(with_abstract)} (Zotero {by_source[ZOTERO]}, OpenAlex {by_source[OPENALEX]})",
             f"  title only: {len(texts) - len(with_abstract)}"]
    counts = vector_counts(cfg, texts)
    if counts is None:
        lines.append("Vectors cached: none (no embedding_model configured)")
    else:
        lines.append(f"Vectors cached ({cfg.embedding_model}): title and abstract {counts['title_abstract']} of "
                     f"{len(with_abstract)}, title only {counts['title_only']} of {len(texts)}")
    conn = open_store_readonly(store_path(cfg.data_dir))
    try:
        lines.append(f"Candidates in the store: {candidate_count(conn)}")
        lines.append(due_line(cfg, conn))
        if conn is not None:
            lines.append(lookback_status(conn))
            lines.extend(_explore_status(cfg, conn))
        lines.append(reference_line(cfg, items))
        lines.append(_adds_line(cfg, conn))
        lines.extend(_candidate_lines(conn, cfg))
        lines.append(alerts_status_line(cfg, conn))
        lines.append(backlog_status_line(conn))
        lines.append(backfill_status_line(conn))
        lines.extend(fit_status_lines(conn, cfg))
    finally:
        if conn is not None:
            conn.close()
    lines.append(budget_status_line(cfg.data_dir, cfg.openalex_api_key))
    # A warning from 7 days before the Anthropic API key's date: past it the Batch API route stops at once.
    warning = expiry_warning(cfg.anthropic_key_expires, today or date.today())
    if warning:
        lines.append(warning)
    return lines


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
    say(budget_line(cfg.openalex_api_key), out)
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
        say(budget_line(cfg.openalex_api_key), out)
    return 1 if stats.enrich is not None and stats.enrich.stopped else 0


def cuts_command(cfg: Config, items: Sequence[Dict[str, Any]], out: Optional[TextIO]) -> int:
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        say("discovery cuts: no candidates store yet (run `discovery run --dry-run`)", out)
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
    say(budget_line(cfg.openalex_api_key), out)
    return 0 if not stats.stopped and not stats.failed else 1


def _topics(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO]) -> int:
    now = datetime.now(timezone.utc)
    conn = open_store(store_path(cfg.data_dir))
    try:
        code = topics_command(openalex_client(cfg.openalex_api_key), conn, items, now, args.recompute, out,
                              frozenset(cfg.topic_exclude))
    finally:
        conn.close()
    if args.recompute:
        say(budget_line(cfg.openalex_api_key), out)
    return code


def _seed_feeds(cfg: Config) -> SeedFeeds:
    """The citation and findpapers feeds' settings: the overlap, and the Engine (built on first use) with the
    Semantic Scholar key only (no email, no proxy)."""
    return SeedFeeds(overlap_days=cfg.discovery_overlap_days, engine=LazyEngine(cfg.s2_api_key or None, contact=cfg.arxiv_mailto))


def _run(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
         factory: Optional[EmbedderFactory] = None, extractor: Extractor = run_claude,
         client_factory: Optional[Any] = None) -> int:
    lists = load_lists(lists_dir(cfg.data_dir))
    feeds = choose_feeds(cfg.discovery_feeds, args.feeds)
    now = datetime.now(timezone.utc)
    path = store_path(cfg.data_dir)
    if args.plan:
        conn = open_store_readonly(path)
        try:
            return plan(conn, lists, feeds, items, window_for(conn, now.date(), cfg.discovery_overlap_days,
                                                              args.since), now, out, cfg.discovery_cuts,
                        frozenset(cfg.topic_exclude), cfg.discovery_overlap_days)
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
                           lambda: budget_line(cfg.openalex_api_key), out, scorer, cfg.discovery_cuts,
                           exclude=frozenset(cfg.topic_exclude), alerts=_alert_source(cfg),
                           s2_key=bool(cfg.s2_api_key), seed=_seed_feeds(cfg), bulk=bulk,
                           since_given=args.since is not None)
            if published:
                sunday.record_counts(conn, args.run_id, {"preprints": published})
            return code
        before = sunday.before_feeds(cfg, conn, items, now, out)
        code = dry_run(conn, clients, lists, feeds, items, window, args.run_id, now,
                       lambda: budget_line(cfg.openalex_api_key), out, scorer, cfg.discovery_cuts, kind=RUN,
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
                            version=learned.get("version"), wait=bool(getattr(args, "scheduled", False)))
        if tri.hand_stop:
            return sunday.hand_stop(conn, args.run_id, before, tri.code, tri.stopped, out)
        return sunday.after_triage(cfg, conn, args.run_id, now, before, code, tri.code, tri.stopped, out,
                                   skipped=tri.skipped)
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
                  s2_client(cfg.s2_api_key), zotero_up=zotero_up)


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


def _real_run(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
              factory: Optional[EmbedderFactory], extractor: Extractor, client_factory: Optional[Any]) -> int:
    """`discovery run` without --dry-run: the whole run under the library and discovery locks, waited for up to 2 hours (section
    14); the inventory is read afresh first, so labels see today's saves."""
    try:
        with locks(cfg.data_dir, BOTH, f"discovery run {args.run_id}", lambda m: say(m, out), wait=LOCK_WAIT_SECONDS):
            try:
                items = sunday.refresh_inventory(cfg)
            except sunday.InventoryError as exc:
                alert(str(exc), out)
                return sunday.EXIT_ZOTERO
            # Ticked papers first: what is added is in Zotero before anything else reads the library.
            ticks_step(cfg, items, out, add_deps())
            return _run(cfg, items, args, out, factory, extractor, client_factory)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _alerts(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`discovery alerts ...`: status and fixture read only and keep no run log; the others log like any run."""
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
    budget = lambda: budget_line(cfg.openalex_api_key)      # noqa: E731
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
        "topics": ((DISCOVERY,), lambda: _topics(cfg, items, args, out)),
        "enrich": ((DISCOVERY,), lambda: _refresh(cfg, args, out)),
    }
    if args.action == "preprints":
        # The catch-up takes the discovery lock itself (its --status and --dry-run only read).
        return None
    return bodies.get(args.action)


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
            return add_ticked_command(cfg, args.dry_run, args.run_id, con.out, add_deps(), args.tick_list, args.yes)
    if args.action == "note":
        args.run_id = run_id_for("discovery-note")
        with run_console(cfg.data_dir, args.run_id, out) as con:
            return note_command(cfg, args.dry_run, args.run_id, con.out)
    items = _inventory(cfg)
    if items is None:
        return 1
    if args.action == "status":
        (out or sys.stdout).write("\n".join(["discovery status", *status_lines(cfg, items)]) + "\n")
        return 0
    if args.action == "cuts":
        return cuts_command(cfg, items, out or sys.stdout)
    if args.action == "backlog":
        return _backlog(cfg, items, args, out, BacklogDeps(factory, extractor, client_factory))
    if args.action == "backfill":
        return _backfill(cfg, items, args, out, BacklogDeps(factory, extractor, client_factory))
    if args.action == "explore":
        return _explore(cfg, items, args, out, factory, extractor, client_factory)
    if args.action == "run" and args.dry_run:
        return _check(cfg, items, args, out or sys.stdout)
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
                code = preprints_command(cfg, items, args, con.out, lambda: budget_line(cfg.openalex_api_key))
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
                    say(budget_line(cfg.openalex_api_key), con.out)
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
