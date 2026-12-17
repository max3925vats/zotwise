"""Build <data_dir>/corpus.sqlite: in full, into a temp file, checked, swapped.

Every build writes corpus.sqlite.tmp from scratch, runs the checks, then renames it over corpus.sqlite
in one step. A failed build or failed check deletes the temp file, logs the reason and leaves the
previous database byte-identical. A single record that cannot be loaded does not fail the build: it is
skipped and named, and keeps its rows from the previous database when that has them. Inputs are read, never written: the corpus JSONs, the snapshot, the
index files from pass A, the reference caches, the state database's citations table and the
embedding cache.
"""

import json
import logging
import os
import sqlite3
import urllib.parse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Collection, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from ..checks.store import current_outcomes, for_extraction
from ..summaries.keys import outside_corpus
from ..summaries.store import read_current as read_summaries
from ..config import Config
from ..refs.cache import OPENALEX_NAME, open_cache_readonly
from ..refs.graph import COLS as CITATION_COLS, RefsView, load_works
from ..related import cache as embed_cache
from ..related.embeddings import cache_revision
from ..related.profile import profile_text
from ..related.select import Thresholds, select_all
from ..render.concepts import ConceptIndex
from ..render.merges import load_merges
from ..render.passes import INDEX_NAME, _load_yaml, load_notenames
from ..render.summary_block import load_context
from ..render.zotero_meta import Snapshot
from ..equations.store import read_current as read_fills
from ..summaries.store import EXPLAINER, SUMMARY
from .links import cooccurrence_rows, link_rows
from .rows import paper_rows, value
from .schema import CHILD_TABLES, COLUMNS, DDL, SCHEMA_VERSION

logger = logging.getLogger(__name__)
TMP_SUFFIX = ".tmp"


class CheckFailed(Exception):
    """A build check failed; the temp file is discarded."""


@dataclass
class BuildResult:
    ok: bool
    reason: Optional[str] = None
    counts: Dict[str, int] = field(default_factory=dict)
    without_vector: Optional[int] = None    # extracted papers with no cached vector; None while Related is off
    # concept_summaries.cited keys not in `papers`, and saved answers citing them.
    # `dangling` counts only qualifying concepts' summaries (due as stale); `hidden_citing` is how
    # many stored summaries of concepts below summary_min_papers or gone cite such papers (hidden, not due).
    dangling: List[str] = field(default_factory=list)
    answers_citing: List[str] = field(default_factory=list)
    hidden_citing: int = 0
    skipped: Dict[str, str] = field(default_factory=dict)   # file name -> reason, records the build could not load

    def line(self) -> str:
        if not self.ok:
            return f"FAILED, previous database kept: {self.reason}"
        missing = f", {self.without_vector} papers without a vector" if self.without_vector else ""
        dangling = ""
        if self.dangling:
            dangling = (f"; summaries cite {len(self.dangling)} papers not in the corpus ({', '.join(self.dangling[:5])}"
                        + (f" +{len(self.dangling) - 5} more" if len(self.dangling) > 5 else "") + ")"
                        + (f", cited by {len(self.answers_citing)} saved answers" if self.answers_citing else ""))
        elif self.answers_citing:
            dangling = f"; {len(self.answers_citing)} saved answers cite papers not in the corpus"
        skipped = ""
        if self.skipped:
            names = sorted(self.skipped)
            skipped = (f"; {len(names)} record{'s' if len(names) != 1 else ''} skipped ({', '.join(names[:5])}"
                       + (f" +{len(names) - 5} more" if len(names) > 5 else "") + ")")
        return (f"built, {self.counts.get('papers', 0)} papers, {self.counts.get('related', 0)} related rows, "
                f"{self.counts.get('fts', 0)} text rows{missing}{dangling}{skipped}")


def _insert(conn: sqlite3.Connection, table: str, rows: List[Any]) -> None:
    cols = ", ".join(f'"{c}"' for c in COLUMNS[table])
    conn.executemany(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(COLUMNS[table]))})", rows)


def _state_citations(state_path: Path) -> List[Any]:
    """A copy of the state database's citations table; empty before any resolution."""
    if not state_path.exists():
        return []
    conn = sqlite3.connect(f"file:{state_path}?mode=ro", uri=True)
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'citations'").fetchone() is None:
            return []
        return conn.execute(f"SELECT {', '.join(CITATION_COLS)} FROM citations "
                            f"ORDER BY {', '.join(CITATION_COLS)}").fetchall()
    finally:
        conn.close()


def _reference_lists(refs_dir: Path, library: Set[str]) -> Dict[str, FrozenSet[str]]:
    """OpenAlex reference lists of library items that have one, for bibliographic coupling."""
    oa = open_cache_readonly(refs_dir / OPENALEX_NAME)
    try:
        works = load_works(oa)
    finally:
        if oa is not None:
            oa.close()
    return {k: frozenset(w.refs) for k, w in works.items() if k in library and w.has_list and w.refs}


def _related_rows(cfg: Config, records: Dict[str, Dict[str, Any]], snapshot: Snapshot,
                  citations: List[Any], paper_concepts: List[Any],
                  held_out: Collection[str] = (), profiles: Optional[Dict[str, str]] = None
                  ) -> Tuple[List[Any], Optional[int]]:
    """The `related` rows, and the count of extracted papers with no cached vector.
    Empty, and no count, until a model and all three thresholds are configured. `profiles`: item key -> profile
    text, read with each record's rows so a record whose profile cannot be read was skipped with them."""
    if not cfg.related_configured:
        return [], None
    model, revision = cfg.embedding_model or "", cfg.embedding_revision or ""
    if profiles is None:
        profiles = {k: profile_text(k, r, snapshot) for k, r in records.items()}
    shas = {k: embed_cache.profile_sha(profiles[k]) for k in records}
    conn = embed_cache.open_readonly(cfg.embeddings_path)
    try:
        by_sha = embed_cache.get_many(conn, model, cache_revision(model, revision), shas.values())
    finally:
        if conn is not None:
            conn.close()
    vectors = {k: by_sha[s] for k, s in shas.items() if s in by_sha}
    without = len(records) - len(vectors)
    if without:
        logger.warning("related: %d extracted paper(s) have no cached vector; content similarity skips them", without)
    # A held-out item is in the snapshot but is no neighbour.
    refs = _reference_lists(cfg.refs_dir, (set(snapshot) | set(records)) - set(held_out))
    # Either layer, either direction: Key References and Cited by already show these.
    cited = {frozenset((c[0], c[1])) for c in citations if c[1] is not None}
    concepts: Dict[str, Set[str]] = {}
    for row in paper_concepts:
        concepts.setdefault(row[0], set()).add(row[1])
    th = Thresholds(cfg.related_min_similarity or 0.0, cfg.related_min_shared_refs or 0,
                    cfg.related_min_coupling or 0.0, cfg.related_top_content, cfg.related_max)
    chosen = select_all(sorted(records), vectors, refs, cited, {k: frozenset(v) for k, v in concepts.items()}, th)
    return [(p, n.key, n.rank, n.similarity, n.shared_refs, n.coupling, json.dumps(list(n.shared_concepts)),
             json.dumps(list(n.signals))) for p, ns in chosen.items() for n in ns], without


def _summary_rows(cfg: Config, entries: List[Dict[str, Any]], index: ConceptIndex,
                  paper_concepts: List[Any], corpus: Optional[Dict[str, str]] = None) -> Tuple[List[Any], List[Any]]:
    """concept_summaries and concept_fts rows, for the concepts whose hub renders
    stored text; none while there is no store. Papers are counted from
    the paper_concepts rows, the resolved rows pass C counts too."""
    ctx = load_context(cfg.summaries_path, cfg.summary_min_papers, corpus)
    rows: List[Any] = []
    fts: List[Any] = []
    if ctx is None:
        return rows, fts
    papers: Dict[str, Set[str]] = {}
    for row in paper_concepts:
        papers.setdefault(row[1], set()).add(row[0])
    ctx = ctx.resolved([(index.concept_key(e["canonical"]), [e["canonical"], *(e.get("aliases") or [])],
                         sorted(papers.get(index.concept_key(e["canonical"]), ()))) for e in entries])
    for e in entries:
        key = index.concept_key(e["canonical"])
        carrying = papers.get(key, set())
        count = len(carrying)
        # What the hub renders, merges and the low-count rule included.
        s, x = ctx.summary(key, carrying), ctx.explainer(key)
        if s is None and x is None:
            continue
        roles = "\n".join(f"- {r}" for r in s.roles) if s else None
        rows.append((key, s.in_library if s else None, roles, s.development if s else None,
                     s.agreements if s else None, json.dumps(list(s.cited)) if s else None, count,
                     s.written_at if s else None, x.explainer if x else None, x.explainer_kind if x else None,
                     x.written_at if x else None))
        if s:
            fts.append((key, SUMMARY, "\n".join([s.in_library, roles or "", s.development, s.agreements])))
        if x:
            fts.append((key, EXPLAINER, x.explainer))
    return rows, fts


def _check(conn: sqlite3.Connection, keys: Sequence[str]) -> None:
    """The build checks: one papers row per corpus item, every child row joins, every concept link joins."""
    have = {r[0] for r in conn.execute("SELECT item_key FROM papers")}
    if have != set(keys) or len(have) != len(keys):
        raise CheckFailed(f"papers has {len(have)} rows for {len(keys)} corpus items")
    for table in CHILD_TABLES:
        n = conn.execute(f"SELECT count(*) FROM {table} WHERE item_key NOT IN (SELECT item_key FROM papers)"
                         ).fetchone()[0]
        if n:
            raise CheckFailed(f"{n} {table} row(s) without a papers row")
    orphans = conn.execute("SELECT DISTINCT item_key, concept_key FROM paper_concepts "
                           "WHERE concept_key NOT IN (SELECT concept_key FROM concepts) LIMIT 5").fetchall()
    if orphans:
        raise CheckFailed("paper_concepts without a concepts row (run pass A first): "
                          + ", ".join(f"{k} {c!r}" for k, c in orphans))
    n = conn.execute("SELECT count(*) FROM concept_summaries WHERE concept_key NOT IN (SELECT concept_key FROM concepts)"
                     ).fetchone()[0]
    if n:
        raise CheckFailed(f"{n} concept_summaries row(s) without a concepts row")


@dataclass(frozen=True)
class Filled:
    without: Optional[int]      # extracted papers without a vector; None while Related is off
    skipped: Dict[str, str]     # file name -> why it could not be loaded
    left_out: List[str]         # skipped item keys with no rows carried from the previous database


def _fill(conn: sqlite3.Connection, cfg: Config, snapshot: Snapshot, paths: Sequence[Path], index_dir: Path,
          view: Optional[RefsView], held_out: Collection[str] = (), previous: Optional[Path] = None) -> Filled:
    """Every table. A record that cannot be loaded is skipped and named; its rows come from `previous`, the
    database this build replaces, when that has them."""
    entries = _load_yaml(index_dir / INDEX_NAME) or []
    index = ConceptIndex(entries, cfg.layout)
    notenames = load_notenames(index_dir)
    _insert(conn, "concepts", [(index.concept_key(e["canonical"]), e["canonical"], json.dumps(e.get("kinds") or []),
                                e.get("papers"), index.hub_path(e["canonical"]).as_posix()) for e in entries])
    records: Dict[str, Dict[str, Any]] = {}
    paper_concepts: List[Any] = []
    fills = read_fills(cfg.equations_path)     # equation transcriptions: an input of the build
    checks = current_outcomes(cfg.checks_path)   # the results and parameters check column
    skipped: Dict[str, str] = {}
    profiles: Dict[str, str] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
            if not isinstance(record, dict):
                raise ValueError("top level is not an object")
            source = record.get("source")
            at = source.get("extracted_at") if isinstance(source, dict) else None
            rows = paper_rows(path.stem, path.parent.name, record, snapshot, notenames, index, view,
                              cfg.layout.paper_dir, fills, for_extraction(checks, path.stem, at))
            # The related rows read the record's profile too; read here, so a field it cannot read is this
            # record's problem like any other.
            if cfg.related_configured:
                profiles[path.stem] = profile_text(path.stem, record, snapshot)
        except (OSError, ValueError, TypeError, AttributeError, KeyError) as exc:
            # One record that cannot be read or parsed, or whose field has a shape the row builders or the profile
            # cannot read (a hand-edited or old record, say `concepts` as a list), fails alone. A bug in these
            # builders would show as every record skipped and named. Anything outside the per-record reads still
            # fails the build, and the previous database stays.
            skipped[path.name] = f"{type(exc).__name__}: {exc}"
            logger.error("corpus database: skipped %s: %s", path.name, skipped[path.name])
            continue
        records[path.stem] = record
        paper_concepts += rows["paper_concepts"]
        for table, table_rows in rows.items():
            _insert(conn, table, table_rows)
    stamps = {k: (r.get("source") or {}).get("extracted_at") or "" for k, r in records.items()
              if isinstance(r.get("source") or {}, dict)}
    skipped_keys = [Path(name).stem for name in skipped]
    carried = _carry_over(conn, previous, skipped_keys) if skipped_keys and previous is not None else {}
    for key, (at, concept_rows) in carried.items():
        stamps[key] = at
        paper_concepts += concept_rows
    _insert(conn, "concept_links", link_rows(entries, load_merges(cfg.merges_path), index))
    summaries, concept_fts = _summary_rows(cfg, entries, index, paper_concepts, stamps)
    _insert(conn, "concept_summaries", summaries)
    _insert(conn, "concept_fts", concept_fts)
    _insert(conn, "concept_cooccurrence", cooccurrence_rows(paper_concepts))
    citations = _state_citations(cfg.state_path)
    _insert(conn, "citations", citations)
    related, without = _related_rows(cfg, records, snapshot, citations, paper_concepts, held_out, profiles)
    _insert(conn, "related", related)
    return Filled(without, skipped, sorted(set(skipped_keys) - set(carried)))


def _carry_over(conn: sqlite3.Connection, previous: Path, keys: Sequence[str]
                ) -> Dict[str, Tuple[str, List[Any]]]:
    """Copy the previous database's rows of `keys` (papers skipped from this build) into this one, so a
    paper that failed to load has not left the corpus and no summary citing it comes due. Returns item key ->
    (its extracted_at, its paper_concepts rows) for the keys it carried. Nothing is carried from a missing,
    unreadable or other-schema database; a key with no papers row there is simply left out."""
    if not previous.is_file():
        return {}
    try:
        old = sqlite3.connect(f"file:{previous}?mode=ro", uri=True)
    except sqlite3.Error as exc:
        logger.warning("corpus database: previous database unreadable, skipped papers left out: %s", exc)
        return {}
    marks = ", ".join("?" * len(keys))
    out: Dict[str, Tuple[str, List[Any]]] = {}
    try:
        version = old.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        if version is None or version[0] != SCHEMA_VERSION:
            logger.warning("corpus database: previous database has another schema, skipped papers left out")
            return {}
        papers = old.execute(f"SELECT {', '.join(COLUMNS['papers'])} FROM papers WHERE item_key IN ({marks})",
                             list(keys)).fetchall()
        found = [r[0] for r in papers]
        if not found:
            return {}
        known = {r[0] for r in conn.execute("SELECT concept_key FROM concepts")}
        fmarks = ", ".join("?" * len(found))
        child: Dict[str, List[Any]] = {}
        for table in CHILD_TABLES:
            cols = ", ".join(f'"{c}"' for c in COLUMNS[table])
            child[table] = old.execute(f"SELECT {cols} FROM {table} WHERE item_key IN ({fmarks})", found).fetchall()
        # A concept gone from the index since then has no row to join; its link is dropped, not the build.
        dropped = [r for r in child["paper_concepts"] if r[1] not in known]
        child["paper_concepts"] = [r for r in child["paper_concepts"] if r[1] in known]
        if dropped:
            logger.warning("corpus database: %d carried concept link(s) name concepts no longer indexed, dropped",
                           len(dropped))
    except sqlite3.Error as exc:
        logger.warning("corpus database: previous database unreadable, skipped papers left out: %s", exc)
        return {}
    finally:
        old.close()
    _insert(conn, "papers", papers)
    for table, rows in child.items():
        _insert(conn, table, rows)
    at = COLUMNS["papers"].index("extracted_at")
    for row in papers:
        out[row[0]] = (row[at] or "", [r for r in child["paper_concepts"] if r[0] == row[0]])
        logger.warning("corpus database: %s keeps its rows from the previous database", row[0])
    return out


def build_database(cfg: Config, snapshot: Snapshot, paths: Sequence[Path], index_dir: Path,
                   view: Optional[RefsView], fingerprint: str, held_out: Collection[str] = ()) -> BuildResult:
    """Full rebuild; `fingerprint` is the render fingerprint this build answers to. `paths` are the
    corpus (eligibility.split); `held_out` items are neither loaded nor a related neighbour."""
    final = cfg.corpus_db_path
    tmp = final.with_name(final.name + TMP_SUFFIX)
    final.parent.mkdir(parents=True, exist_ok=True)
    conn: Optional[sqlite3.Connection] = None
    try:
        tmp.unlink(missing_ok=True)
        conn = sqlite3.connect(tmp)
        conn.executescript(DDL)
        filled = _fill(conn, cfg, snapshot, paths, index_dir, view, held_out, final)
        without = filled.without
        _check(conn, [p.stem for p in paths if p.stem not in set(filled.left_out)])
        counts = {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in COLUMNS}
        skipped_keys = sorted(Path(name).stem for name in filled.skipped)
        was_incomplete = bool(skipped_records(final))
        # A build that skipped a record stores no fingerprint: it never reads as current for this corpus, so
        # the next build tries the record again instead of leaving a paper with no earlier rows missing.
        meta = {"schema_version": SCHEMA_VERSION,
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                **({} if skipped_keys else {"corpus_fingerprint": fingerprint}),
                "skipped_records": json.dumps(skipped_keys), "library_items": str(len(snapshot)),
                "extracted_items": str(counts["papers"]), "embedding_model": cfg.embedding_model or "",
                "embedding_revision": cfg.embedding_revision or "",
                "papers_without_vector": "" if without is None else str(without),
                **{f"rows.{t}": str(n) for t, n in counts.items()}}
        conn.executemany("INSERT INTO meta (key, value) VALUES (?, ?)", [(k, value(v)) for k, v in meta.items()])
        conn.commit()
        conn.close()
        os.replace(tmp, final)
    except Exception as exc:  # any failure: discard the temp file, keep the previous database
        if conn is not None:
            conn.close()
        if tmp.is_file():
            tmp.unlink()
        reason = f"{type(exc).__name__}: {exc}"
        logger.error("corpus database build failed, previous database kept: %s", reason)
        return BuildResult(False, reason)
    logger.info("corpus database: %s", ", ".join(f"{t} {n}" for t, n in counts.items()))
    if skipped_keys or was_incomplete:
        _log_skipped(cfg, skipped_keys)
    # The database is already in place, so a report that cannot be made must not turn the build into a failure.
    try:
        found = _dangling(cfg, final, index_dir)
    except (OSError, ValueError, sqlite3.Error) as exc:
        logger.warning("corpus database: the report of summaries and answers citing papers outside the corpus "
                       "could not be made (dangling check skipped): %s", exc)
        found = Dangling([], [], [])
    for key in found.due:
        logger.warning("concept summaries cite %s, which is not in the corpus (gone, or held out on its PDF)", key)
    if found.hidden:
        logger.info("%d stored summaries of concepts below summary_min_papers or no longer in the index cite papers "
                    "outside the corpus; hidden, not due", len(found.hidden))
    for name in found.answers:
        logger.warning("saved answer %s cites a paper no longer in the corpus", name)
    return BuildResult(True, None, counts, without, found.due, found.answers, len(found.hidden), filled.skipped)


def skipped_records(db: Path) -> List[str]:
    """The keys the database was built without; none when it is missing, unreadable or older."""
    if not db.is_file():
        return []
    try:
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM meta WHERE key = 'skipped_records'").fetchone()
        finally:
            conn.close()
        keys = json.loads(row[0]) if row else []
    except (sqlite3.Error, ValueError):
        return []
    return [str(k) for k in keys] if isinstance(keys, list) else []


def _log_skipped(cfg: Config, keys: List[str]) -> None:
    """One `corpus-db` run log line, from a build that skipped records and from the first build after one, so
    the weekly note reads from its newest line whether the database the week left is incomplete. Builds that
    skip nothing after one that skipped nothing add no line."""
    line = {"type": "corpus-db", "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "skipped": keys}
    try:
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        with (cfg.data_dir / "run_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except OSError as exc:
        # The database is already in place; a line that cannot be written must not fail the build.
        logger.warning("corpus database: the run log line could not be written: %s", exc)


@dataclass(frozen=True)
class Dangling:
    due: List[str]          # cited keys outside the corpus, of qualifying concepts' summaries (due as stale)
    hidden: List[str]       # stored summary keys of concepts below the minimum or gone that cite such keys
    answers: List[str]      # saved answers citing any cited key outside the corpus


def hidden_citing(cfg: Config, db: Path) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """(qualifying concept key -> its summary's cited keys outside the corpus, other stored summary key -> the
    same), from the summaries store and the built corpus database. Only a qualifying
    concept's summary is due as stale; any other is hidden and never due, so it is not counted as due."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        papers = {r[0] for r in conn.execute("SELECT item_key FROM papers")}
        counts = {k: n or 0 for k, n in conn.execute("SELECT concept_key, papers FROM concepts")}
    finally:
        conn.close()
    # From the store, not concept_summaries: the build hides a summary citing a paper outside the corpus
    # so the table never holds the dangling keys this reports.
    qualifying = {k for k, n in counts.items() if n >= cfg.summary_min_papers}
    return outside_corpus(read_summaries(cfg.summaries_path), qualifying, papers)


def _dangling(cfg: Config, db: Path, index_dir: Path) -> Dangling:
    """Cited keys outside the corpus (no `papers` row) of qualifying concepts' stored summaries, the stored
    summaries of other concepts that cite such keys, and the saved ask answers that link to any
    of their notes. A report, not a failed check: a qualifying concept's summary is due as stale and hidden;
    one below `summary_min_papers`, absorbed or gone is hidden and not due."""
    due, hidden = hidden_citing(cfg, db)
    dangling = sorted({k for keys in due.values() for k in keys})
    every = sorted({k for keys in (*due.values(), *hidden.values()) for k in keys})
    folder = cfg.vault_root / cfg.answers_dir
    if not every or not folder.is_dir():
        return Dangling(dangling, sorted(hidden), [])
    names = load_notenames(index_dir)
    # An answer cites a paper by an obsidian:// link to its note, the path URL-encoded.
    needles = [urllib.parse.quote(n, safe="") for k in every if (n := names.get(k))]
    answers = sorted(p.name for p in folder.glob("*.md")
                     if any(x in p.read_text(encoding="utf-8", errors="replace") for x in needles))
    return Dangling(dangling, sorted(hidden), answers)
