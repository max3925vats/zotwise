"""`zotwise discovery status`: what discovery holds, read only.

The Zotero snapshot (dated once, at the top), the store, the embedding cache: each opened read-only, nothing
created; no network call and no model load. Every "above the bar" here is the bar in use (`active_model`: the
learned score once it is on), as triage uses it, so the screen never mixes models. The weekly queue is one line
(queue.due_line); papers held out of weekly triage, explore-only papers and backlog or backfill papers each have a
line of their own, counted by the same functions the control status reads.
"""

import json
import re
import sqlite3
import time
from datetime import date, datetime, timezone
from pathlib import Path
from typing import AbstractSet, Any, Dict, List, Optional, Sequence, Set, Tuple

from ..config import Config
from ..lock import DISCOVERY, held_by, lock_path
from ..waiting import discovery_run_live
from .adds import add_counts
from .alerts.command import status_line as alerts_status_line
from .backfill.command import candidate_counts as backfill_counts
from .bars import Bar, active_model, stored_bar
from .budget_file import status_line as budget_status_line
from .cuts import CENTERED, Removal, alerts_feed_on, excluded, on_line
from .fit.command import status_lines as fit_status_lines
from .outcome import run_outcome
from .queue import backlog_only_ids, cut_removal, due_line, explore_only, held_out
from .reference import REFERENCE, learning, reference_line
from .store import candidate_count, not_weekly, open_store_readonly, store_path
from .triage.apikey import expiry_warning
from .score import keys_hash
from .vectors import OPENALEX, ZOTERO, PaperText, library_shas, library_texts, vector_counts


def snapshot_line(cfg: Config) -> str:
    """The day of the Zotero snapshot the library counts read, so a stale one shows."""
    path = cfg.zotero_out_dir / "inventory.json"
    try:
        day = date.fromtimestamp(path.stat().st_mtime)
    except OSError:
        return "Zotero snapshot: none (no inventory.json yet)"
    return f"Zotero snapshot: {day.isoformat()} (the library counts below read it)"


def _bar_in_use(conn: Any, cfg: Config) -> Optional[Bar]:
    """The bar in use, as triage reads it: the learned one when one is on, else the newest cold bar."""
    if conn is None:
        return None
    try:
        return active_model(conn, cfg)
    except sqlite3.OperationalError:
        return None     # a read-only store from before the bars columns


def _version_in_use(conn: Any, cfg: Config) -> Optional[str]:
    bar = _bar_in_use(conn, cfg)
    return bar.model_version if bar else None


def store_lines(conn: Optional[sqlite3.Connection]) -> List[str]:
    """The candidate lines that sit right under "Candidates in the store"."""
    if conn is None:
        return []
    by_feed = dict(conn.execute("SELECT feed, COUNT(DISTINCT cand_id) FROM sightings GROUP BY feed").fetchall())
    in_lib = int(conn.execute("SELECT COUNT(*) FROM candidates WHERE in_library = 1").fetchone()[0])
    lines = [f"  in the library: {in_lib}, not in the library: {candidate_count(conn) - in_lib}"]
    if by_feed:
        # Sightings of every run kind (backlog, backfill, explore and dry runs too), library papers included.
        lines.append("  sightings by feed (all runs; a paper counts once in each feed that saw it): "
                     + ", ".join(f"{f} {by_feed[f]}" for f in sorted(by_feed)))
    return lines


def cut_lines(conn: Any, cfg: Config, digest: Optional[str] = None, removal: Optional[Removal] = None) -> List[str]:
    """The cuts that are on, what each removes, then the model block. `removal`: the cut sets when the caller has
    them already."""
    if conn is None:
        return [on_line(cfg.discovery_cuts)]
    if removal is None:
        removal = excluded(conn, cfg.data_dir, set(cfg.discovery_cuts), frozenset(cfg.topic_exclude),
                           alerts_feed_on(cfg))
    gone = removal.union(cfg.discovery_cuts)
    lines = [on_line(cfg.discovery_cuts)]
    counted = [f"{n} {len(removal.removed[n])}" for n in cfg.discovery_cuts if n in removal.removed]
    if counted:
        # Retired candidates are counted here, as is what each other cut removes. Scores and verdicts given before
        # a cut was turned on stay in the store, so the line says what happens from now on.
        lines.append("  removed (no longer scored or triaged): " + ", ".join(counted) + f"; {len(gone)} in all")
    if cfg.topic_exclude and "retired" in removal.removed:
        lines.append(f"  retired because their topics are in topic_exclude ({', '.join(cfg.topic_exclude)}): "
                     f"{len(removal.by_exclusion)}")
    lines.extend(f"  {n}" for n in removal.notes)
    return lines + score_lines(conn, cfg, set(gone), digest)


def _model_heading(bar: Bar) -> str:
    fmt = lambda v: "-" if v is None else f"{v:.4f}"   # noqa: E731
    if bar.learned:
        return (f"Learned model {bar.model_version} (in use, on the cold model {bar.base_version}): bar "
                f"{fmt(bar.title_abstract)}")
    return (f"Cold model {bar.model_version} (in use): bar title and abstract {fmt(bar.title_abstract)}, title only "
            f"{fmt(bar.title_only)}")


def _other_vectors(conn: Any, cfg: Config, bar: Bar, digest: Optional[str]) -> bool:
    """Whether the cold bar in use (or the learned bar's base) was computed for a library vector set other than the
    current one (`digest`, its key hash): the next run or `discovery score` computes a bar for the current set."""
    if digest is None:
        return False    # no embedding model configured: the current set cannot be told
    try:
        current = stored_bar(conn, digest, CENTERED in cfg.discovery_cuts)
    except sqlite3.OperationalError:
        return False
    return current is None or current.model_version != (bar.base_version if bar.learned else bar.model_version)


def score_lines(conn: Any, cfg: Config, gone: Set[int], digest: Optional[str] = None) -> List[str]:
    """The bar in use (learned or cold, as triage reads it), then the candidates outside the library (less what a
    cut that is on removes) scored under it, above it, and unscored in two parts: those the weekly run never scores
    (backlog, backfill or explore only, or with no sighting) and the rest. The heading and the counts under it name
    the same bar; with `digest`, the key hash of the current library vectors, a bar computed for another vector set
    says so."""
    bar = _bar_in_use(conn, cfg)
    if bar is None:
        return ["Model: none yet (run `discovery score`)"]
    version = bar.model_version
    outside = {int(r[0]) for r in conn.execute("SELECT cand_id FROM candidates WHERE in_library = 0")} - gone
    rows = conn.execute("SELECT cand_id, above_bar FROM scores WHERE model_version = ?", (version,)).fetchall()
    above = {int(r[0]): int(r[1] or 0) for r in rows if int(r[0]) in outside}
    unscored = outside - set(above)
    never = unscored & not_weekly(conn)
    parts = (f" ({len(never)} the weekly run never scores: backlog, backfill or explore only, or no sighting; "
             f"{len(unscored) - len(never)} weekly-scorable)") if unscored else ""
    stale = (["  computed for an earlier set of library vectors: the next run or `discovery score` computes the "
              "bar for the current set"] if _other_vectors(conn, cfg, bar, digest) else [])
    return [_model_heading(bar), *stale,
            f"  candidates scored {len(above)}, above the bar {sum(above.values())}, unscored {len(unscored)}{parts}"]


def labels_line(conn: sqlite3.Connection) -> str:
    """The labels by kind, as the labels sync prints them after a run (`pos zotero_save`, `neg unsaved`, ...)."""
    kinds = [f"{r[0]} {r[1]} {r[2]}" for r in conn.execute(
        "SELECT label, source, COUNT(*) FROM labels GROUP BY label, source ORDER BY label, source")]
    return "Labels: " + (", ".join(kinds) if kinds else "none yet")


# The holder a real run writes into the discovery lock; a collect-only run's id ends in `-discovery-collect`.
_REAL_RUN_HOLDER = re.compile(r"discovery run ((\d{8}T\d{6}Z)-discovery-run)$")


def fetching_run(conn: sqlite3.Connection, data_dir: Path) -> Optional[Tuple[str, str]]:
    """(run id, local day) of a real run that holds the discovery lock and has no `runs` row yet: a run writes its
    row as it starts, just after taking its locks, so this covers that moment and a run of an older zotwise, whose
    row came only when its feeds ended; until then the newest row is the previous run's."""
    holder = held_by(lock_path(data_dir, DISCOVERY))
    m = _REAL_RUN_HOLDER.search(holder or "")
    if m is None or conn.execute("SELECT 1 FROM runs WHERE run_id = ?", (m.group(1),)).fetchone():
        return None
    started = datetime.strptime(m.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
    return m.group(1), started.astimezone().date().isoformat()


def last_run_line(conn: Optional[sqlite3.Connection], data_dir: Optional[Path] = None) -> str:
    """The newest real run's outcome in parts: the `runs` row's own outcome is written when the feeds end, so it
    says nothing about triage and the note. With `data_dir`, a run with no triage record reads "not finished"
    only while it holds its lock or waits for usage, and "stopped" after; a row with no outcome yet reads "feeds
    running" while the run lives and "stopped before the feeds finished" after."""
    if conn is None:
        return "Last discovery run: none yet"
    fetching = None if data_dir is None else fetching_run(conn, data_dir)
    if fetching is not None:
        return f"Last discovery run, {fetching[1]}: {run_outcome(None, {})['text']}"
    row = conn.execute("SELECT run_id, start, outcome, counts FROM runs WHERE kind = 'run' ORDER BY start DESC "
                       "LIMIT 1").fetchone()
    if row is None:
        return "Last discovery run: none yet"
    counts: Dict[str, Any] = json.loads(row[3]) if row[3] else {}
    triaged_now = None
    if not isinstance(counts.get("triage"), dict):
        try:
            triaged_now = int(conn.execute("SELECT COUNT(DISTINCT cand_id) FROM triage WHERE run_id = ?",
                                           (row[0],)).fetchone()[0])
        except sqlite3.OperationalError:
            triaged_now = None      # no triage table yet
    try:
        day = datetime.fromisoformat(str(row[1])).astimezone().date().isoformat()
    except ValueError:
        day = str(row[1])[:10]
    live = True if data_dir is None else discovery_run_live(data_dir, str(row[0]), time.time())
    return f"Last discovery run, {day}: {run_outcome(row[2], counts, triaged_now, live=live)['text']}"


def held_line(cfg: Config, conn: sqlite3.Connection) -> str:
    """Papers held out of weekly triage. The hold outlives `explore migrate`, which turns them into an explore run,
    so the line names that run rather than saying they wait for explore."""
    h = held_out(cfg, conn)
    if not h["held"]:
        return "Held out of weekly triage: 0"
    where = (f"in the explore run '{h['explore_run']}' since the migrate" if h["explore_run"]
             else "no explore run holds them yet: `zotwise discovery explore migrate` makes them one")
    return f"Held out of weekly triage: {h['held']:,} ({where}; {h['above_bar']:,} above the bar)"


def explore_only_line(conn: sqlite3.Connection, cfg: Config, gone: Optional[AbstractSet[int]] = None) -> str:
    return (f"Explore only: {explore_only(conn, cfg, gone):,} (outside the library, seen only by explore runs, not cut; "
            f"each explore run triages its own)")


def explore_waiting(cfg: Config, conn: sqlite3.Connection, removal: Optional[Removal] = None) -> List[str]:
    """Explore runs with papers above the bar still to triage, when any. `removal`: the screen's cut set."""
    from .explore.report import waiting_line
    from .explore.tables import has_tables
    if not has_tables(conn):
        return []
    line = waiting_line(cfg, conn, _version_in_use(conn, cfg), removal)
    return [line] if line else []


def backlog_status_line(conn: Optional[sqlite3.Connection], version: Optional[str] = None,
                        gone: AbstractSet[int] = frozenset()) -> str:
    """Backlog and backfill candidates outside the library (explore-only ones have their own line) and not removed
    by a cut that is on (`gone`), as on every other line; how many are scored under the bar in use and triaged."""
    if conn is None:
        return "Backlog and backfill candidates: none"
    try:
        ids = backlog_only_ids(conn) - set(gone)
        scored = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM scores WHERE model_version = ?",
                                                  (version,))}
        triaged = {int(r[0]) for r in conn.execute("SELECT DISTINCT cand_id FROM triage")}
    except sqlite3.OperationalError:
        return "Backlog and backfill candidates: none"     # a read-only store from before these tables
    return (f"Backlog and backfill candidates (not in the weekly run, outside the library, not cut): {len(ids)}, "
            f"scored under the bar in use {len(ids & scored)}, triaged {len(ids & triaged)}")


def backfill_status_line(conn: Optional[sqlite3.Connection], version: Optional[str] = None,
                         gone: AbstractSet[int] = frozenset()) -> str:
    """Backfill-only candidates not in the library and not cut, how many are scored under the bar in use
    (`version`), as the backlog line counts them, and triaged."""
    if conn is None:
        return "Backfill candidates: none"
    try:
        n, scored, triaged = backfill_counts(conn, gone, in_use=True, version=version)
    except sqlite3.OperationalError:
        return "Backfill candidates: none"    # a read-only store from before these tables
    return (f"Backfill candidates (not in the weekly run, outside the library, not cut): {n}, scored under the bar "
            f"in use {scored}, triaged {triaged}")


def adds_line(cfg: Config, conn: Optional[sqlite3.Connection]) -> str:
    """The tick step's setting and what it has done."""
    if not cfg.discovery_add_collection:
        return "Ticked papers: off (discovery_add_collection is empty)"
    done = add_counts(conn) if conn is not None else {}
    return (f'Ticked papers: added to "{cfg.discovery_add_collection}"; {done.get("added", 0)} added so far, '
            f'{done.get("already", 0)} were in Zotero already')


def _library_lines(cfg: Config, texts: Sequence[PaperText], items: Sequence[Dict[str, Any]]) -> List[str]:
    with_abstract = [t for t in texts if t.title_abstract]
    by_source = {s: sum(1 for t in with_abstract if t.abstract_source == s) for s in (ZOTERO, OPENALEX)}
    # library_texts leaves out Reference papers and items without a title: two different reasons, counted apart.
    reference = sum(1 for i in items if i.get(REFERENCE))
    untitled = len(learning(items)) - len(texts)
    lines = [snapshot_line(cfg),
             f"Library papers used by discovery: {len(texts)} ({reference} Reference paper"
             f"{'s' if reference != 1 else ''} left out; {untitled} without a title)",
             f"  with an abstract: {len(with_abstract)} (Zotero {by_source[ZOTERO]}, OpenAlex {by_source[OPENALEX]})",
             f"  title only: {len(texts) - len(with_abstract)}"]
    counts = vector_counts(cfg, texts)
    if counts is None:
        lines.append("Vectors cached: none (embedding_model or embedding_revision not set)")
    else:
        lines.append(f"Vectors cached ({cfg.embedding_model}): title and abstract {counts['title_abstract']} of "
                     f"{len(with_abstract)}, title only {counts['title_only']} of {len(texts)}")
    return lines


def status_lines(cfg: Config, items: Sequence[Dict[str, Any]], today: Optional[date] = None) -> List[str]:
    texts = library_texts(cfg, items)
    lines = _library_lines(cfg, texts, items)
    # The key hash of the library vectors the next scoring reads: the bar stored for it is the cold bar in use.
    shas = library_shas(cfg, texts)
    digest = None if shas is None else keys_hash(*shas)
    conn = open_store_readonly(store_path(cfg.data_dir))
    try:
        # The cut set reads the whole store: worked out once here, for every line that leaves cut papers out. None
        # (no store, or a store too old for a cut) lets each line work it out, or fail, as it would alone.
        removal = cut_removal(cfg, conn)
        gone = None if removal is None else set(removal.union(cfg.discovery_cuts))
        lines.append(f"Candidates in the store: {candidate_count(conn)}")
        lines.extend(store_lines(conn))
        if conn is not None:
            lines.append(labels_line(conn))
        lines.append(due_line(cfg, conn, gone=gone))
        lines.append(last_run_line(conn, cfg.data_dir))
        if conn is not None:
            lines.append(held_line(cfg, conn))
            lines.append(explore_only_line(conn, cfg, gone))
            lines.extend(explore_waiting(cfg, conn, removal))
        lines.append(reference_line(cfg, items))
        lines.append(adds_line(cfg, conn))
        lines.extend(cut_lines(conn, cfg, digest, removal))
        lines.append(alerts_status_line(cfg, conn))
        version = _version_in_use(conn, cfg)
        gone = gone or set()
        lines.append(backlog_status_line(conn, version, gone))
        lines.append(backfill_status_line(conn, version, gone))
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


__all__ = ["adds_line", "backfill_status_line", "backlog_status_line", "cut_lines", "fetching_run", "held_line",
           "last_run_line", "score_lines", "snapshot_line", "status_lines", "store_lines"]
