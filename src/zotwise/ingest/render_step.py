"""The render step of an ingest run: render when a JSON was added or a snapshot field a note reads changed.

The render is pass A, the corpus database build, then pass B and C,
over the newest-JSON-per-key corpus, the same as `zotwise all` with no version. Unchanged notes and hubs are not written (the passes'
own write-if-changed), so a render with nothing new costs reads only.

"Changed" is judged against the last render that succeeded, not against the previous
inventory: the state database keeps a fingerprint of (every corpus JSON's bytes, every
corpus paper's note-relevant Zotero fields, the reference layer, what related works read: the
embedding model and revision, the three thresholds and the OpenAlex cache,
concepts_merges.yaml, and the render format version in render/format_version.py). A render that failed or was interrupted,
an inventory refreshed by `zotwise zotero inventory` in between, or a JSON moved to
_invalid/ or _superseded/ therefore all still lead to a render on the next run.
"""

import hashlib
import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ..config import DEFAULT_MAP_MIN_SIMILARITY, Config
from ..checks.store import current_outcomes, render_digest as checks_digest
from ..db.build import build_database
from ..db.stand_in import stand_in_records
from ..eligibility import corpus_paths, split
from ..render.citations import corpus_bibs
from ..render.corpus import newest_per_key
from ..render.errors import RenderError
from ..render import last_render
from ..render.format_version import RENDER_FORMAT_VERSION
from ..render.hubs import pass_c
from ..conceptmap.model import MapError
from ..conceptmap.step import prepare as map_prepare, write as map_write
from ..render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_notes
from ..render.paths import DEFAULT_LAYOUT, MAP_DIR, check_paths
from ..render.record_shape import shape_problem
from ..render.related_block import RelatedContext, load_related
from ..refs.graph import RefsView, openalex_digest
from ..render.summary_block import SummaryContext, extracted_at_map, load_context
from ..equations.store import read_current as read_fills, store_digest as fills_digest
from ..summaries.store import store_digest

logger = logging.getLogger(__name__)

# Item fields some note, note name, hub row or paper order reads.
NOTE_FIELDS = ("item_type", "title", "creators", "date", "year", "doi", "doi_source", "publication_title",
               "book_title", "institution", "proceedings_title", "date_added")


def _fingerprint(item: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if item is None:
        return None
    pdfs = sorted(a["attachment_key"] for a in item.get("attachments") or [] if a.get("is_pdf"))
    return {**{f: item.get(f) for f in NOTE_FIELDS}, "pdf_attachments": pdfs}


def corpus_fingerprint(inventory: Dict[str, Any], out_dir: Path, refs_digest: Optional[str] = None,
                       related: Sequence[Any] = ()) -> str:
    """One hash over what a render reads: each corpus JSON (path and bytes), its Zotero fields, the
    reference layer pass B reads (the `citations` table; None before any
    resolution), and the related works inputs (see `fingerprint_for`)."""
    items = {i["item_key"]: i for i in inventory["items"]}
    digest = hashlib.sha256()
    digest.update(json.dumps(["refs", refs_digest]).encode())
    digest.update(json.dumps(["related", *related]).encode())
    for path in newest_per_key(out_dir):
        entry = [path.parent.name, path.stem, hashlib.sha256(path.read_bytes()).hexdigest(),
                 _fingerprint(items.get(path.stem))]
        digest.update(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode())
    return digest.hexdigest()


def _entries(index_dir: Path) -> List[Dict[str, Any]]:
    path = index_dir / INDEX_NAME
    return (_load_yaml(path) or []) if path.exists() else []


def canonical_changes(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> List[str]:
    """`old -> new` for each canonical that is now an alias of another entry (hub renames)."""
    now = {e["canonical"] for e in after}
    alias_of = {a: e["canonical"] for e in after for a in e.get("aliases") or []}
    return [f"{e['canonical']} -> {alias_of[e['canonical']]}" for e in before
            if e["canonical"] not in now and e["canonical"] in alias_of]


def _file_digest(path: Path) -> Optional[str]:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else None


def related_inputs(cfg: Config) -> List[Any]:
    """Everything `related` reads besides the corpus and the citations table: model, revision, the three
    thresholds (None while unset) and the OpenAlex cache. The cache is in even while Related is off, so
    turning it on never meets a stale fingerprint, and a new list for an unextracted paper counts too."""
    return [cfg.embedding_model, cfg.embedding_revision, cfg.related_min_similarity,
            cfg.related_min_shared_refs, cfg.related_min_coupling, openalex_digest(cfg.refs_dir)]


def fingerprint_for(cfg: Config, inventory: Dict[str, Any], refs: Optional[RefsView]) -> str:
    """corpus_fingerprint plus what every note and hub also depends on: concepts_merges.yaml (pass A
    folds it into the index) and the render format version, so a change to what notes contain re-renders."""
    extra: List[Any] = ["format", RENDER_FORMAT_VERSION, "merges", _file_digest(cfg.merges_path)]
    # The fingerprint covers the summaries store, since pass C renders from it. Added only once a store exists, so a
    # library without one keeps the fingerprint (and owes no render) it had before summaries existed.
    summaries = store_digest(cfg.summaries_path)
    if summaries is not None:
        extra += ["summaries", summaries]
    # The fingerprint covers the equation fill store, added the same way.
    fills = fills_digest(cfg.equations_path)
    if fills is not None:
        extra += ["equation_fills", fills]
    # The config.toml settings a note or hub shows. Added only when set away from the default, so
    # a config.toml without them keeps the fingerprint (and owes no render) it had before they existed.
    shown = {"related_top_content": (cfg.related_top_content, 10), "related_max": (cfg.related_max, 5),
             "paper_dir": (str(cfg.layout.paper_dir), str(DEFAULT_LAYOUT.paper_dir)),
             "hub_dir": (str(cfg.layout.hub_dir), str(DEFAULT_LAYOUT.hub_dir)),
             "hub_sparse_dir": (str(cfg.layout.sparse_dir), str(DEFAULT_LAYOUT.sparse_dir)),
             "briefing_concepts_dir": (str(cfg.layout.briefing_dir), str(DEFAULT_LAYOUT.briefing_dir)),
             "summary_min_papers": (cfg.summary_min_papers, 3)}
    extra += [[k, v] for k, (v, default) in shown.items() if v != default]
    # The concept map: hubs show their place in it and the map notes render from it. Added only once the file
    # exists, as above.
    concept_map = _file_digest(cfg.map_path)
    if concept_map is not None:
        extra += ["concept_map", concept_map]
        if cfg.map_dir != MAP_DIR or cfg.map_place_min_share != 0.4:
            extra += ["map_settings", str(cfg.map_dir), cfg.map_place_min_share]
        if cfg.map_place_min_similarity != DEFAULT_MAP_MIN_SIMILARITY:
            extra += ["map_place_min_similarity", cfg.map_place_min_similarity]
    # The check store is a render input (notes show check flags), added the same way.
    checks = checks_digest(cfg.checks_path)
    if checks is not None:
        extra += ["checks", checks]
    # Who is held out of the corpus. A PDF replaced in place changes no JSON and no
    # attachment key, so the set itself is covered; added only when non-empty, as above.
    snapshot = {i["item_key"]: i for i in inventory["items"]}
    held = split(newest_per_key(cfg.out_dir), snapshot, cfg.state_path)[1]
    if held:
        extra += ["held_out", sorted(held.items())]
    return corpus_fingerprint(inventory, cfg.out_dir, refs.digest if refs else None, [*related_inputs(cfg), *extra])


def related_context(cfg: Config, snapshot: Dict[str, Dict[str, Any]]) -> Optional[RelatedContext]:
    """What pass B renders the related works block from; None while no model and thresholds are configured."""
    if not cfg.related_configured:
        return None
    return load_related(cfg.corpus_db_path, load_notenames(cfg.index_dir), snapshot,
                        corpus_bibs(newest_per_key(cfg.out_dir)), cfg.layout.paper_dir)


def summary_context(cfg: Config) -> Optional[SummaryContext]:
    """The stored summaries and explainers pass C renders; None without a store."""
    # Pass C resolves which stored text a merged concept renders itself, from the papers it reads. The corpus
    # map hides a summary citing a paper that left the corpus or was extracted again, until it is rewritten.
    if not cfg.summaries_path.exists():
        return None
    try:
        corpus: Optional[Dict[str, str]] = extracted_at_map(corpus_paths(cfg))
    except RenderError:
        corpus = None
    return load_context(cfg.summaries_path, cfg.summary_min_papers, corpus)


def unreadable_records(paths: Sequence[Path], snapshot: Optional[Dict[str, Dict[str, Any]]] = None) -> Dict[str, str]:
    """File name -> why, for each corpus JSON that cannot be read as a JSON object, or whose fields have a shape the
    corpus-wide passes cannot read (a hand edit or an old record); both are skipped the same way."""
    out: Dict[str, str] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError) as exc:
            out[path.name] = f"cannot be read as JSON: {exc}"
            continue
        if not isinstance(record, dict):
            out[path.name] = "not a JSON object"
            continue
        why = shape_problem(path.stem, record, snapshot)
        if why is not None:
            out[path.name] = why
    return out


def render_corpus(cfg: Config, snapshot: Dict[str, Dict[str, Any]], refs: Optional[RefsView] = None,
                  fingerprint: str = "") -> Dict[str, Any]:
    """The corpus render (below); a render without failures is recorded as the last successful one."""
    result = _render_corpus(cfg, snapshot, refs, fingerprint)
    if not result.get("failed"):
        # The render itself worked, so a record that cannot be written (a full disk) warns and fails nothing.
        try:
            last_render.record(cfg.data_dir, "corpus render")
        except OSError as exc:
            logger.warning("the last render record could not be written: %s", exc)
    return result


def _render_corpus(cfg: Config, snapshot: Dict[str, Dict[str, Any]], refs: Optional[RefsView] = None,
                   fingerprint: str = "") -> Dict[str, Any]:
    """Pass A, the database build, B, C; returns the report's render section. A RenderError is reported,
    not raised: the extractions already happened and the run log must still be written. A failed
    database build keeps the previous database, pass B reads that one, and the render counts as
    failed so it stays owed."""
    paths = newest_per_key(cfg.out_dir)
    # Items gone from Zotero or held out on their PDF render
    # their notes, and nothing else reads them.
    corpus, held = split(paths, snapshot, cfg.state_path)
    # One file that will not parse, or whose fields have a shape the passes cannot read, fails alone: named, its note
    # left as it is, instead of stopping the whole render. The database build still gets it, so it skips it and carries the paper's rows from the previous
    # database: the paper has not left the corpus, and no summary citing it comes due. Passes A and C keep its
    # concepts and hub rows from those same rows, read before the build replaces them, so a hub only it carried
    # is not deleted or parked meanwhile. A paper the database never had is left out of the index and hubs.
    unreadable = unreadable_records(paths, snapshot)
    for name, why in sorted(unreadable.items()):
        logger.error("render: skipped %s: %s", name, why)
    readable = [p for p in paths if p.name not in unreadable]
    in_corpus = {p.name for p in corpus}
    stand_ins = stand_in_records(cfg.corpus_db_path, [Path(n).stem for n in unreadable if n in in_corpus])
    before = _entries(cfg.index_dir)
    try:
        check_paths(cfg.vault_root, cfg.layout)
        pass_a(readable, cfg.index_dir, cfg.merges_path, snapshot, held, stand_ins)
        after = _entries(cfg.index_dir)
        db = build_database(cfg, snapshot, corpus, cfg.index_dir, refs, fingerprint, held)
        related = related_context(cfg, snapshot)
        notes = render_notes(readable, cfg.vault_root, cfg.index_dir, snapshot, refs, related, cfg.layout,
                             read_fills(cfg.equations_path), held, current_outcomes(cfg.checks_path))
        # The concept map: new hubs placed (from the database just built) before pass C shows their Map: line.
        concept_map = map_prepare(cfg)
        entries = _load_yaml(cfg.index_dir / INDEX_NAME) or []
        hubs = pass_c([p for p in corpus if p.name not in unreadable], cfg.vault_root, entries, load_notenames(cfg.index_dir), snapshot, layout=cfg.layout,
                      summaries=summary_context(cfg), map_lines=concept_map.hub_lines(), stand_ins=stand_ins)
        map_write(cfg, concept_map)
    except (RenderError, MapError) as exc:
        logger.error("render failed: %s", exc)
        return {"failed": [str(exc)]}
    except (OSError, ValueError) as exc:
        # Pass-level reads (an index file, the snapshot, a hub folder); reported like a RenderError so
        # the run log is still written and the render stays owed.
        logger.error("render failed: %s: %s", type(exc).__name__, exc)
        return {"failed": [f"{type(exc).__name__}: {exc}"]}
    return {
        "papers": len(paths),
        "held_out": sorted(held),
        "unreadable": {name: unreadable[name] for name in sorted(unreadable)},
        # Those whose concepts and hub rows came from the corpus database.
        "unreadable_kept": sorted(f"{k}.json" for k in stand_ins),
        "notes_changed": len(notes.changed), "notes_renamed": notes.renamed,
        "hubs_written": len(hubs.written), "hubs_renamed": hubs.renamed, "hubs_moved": hubs.moved,
        "hubs_deleted": hubs.deleted, "hubs_parked": hubs.parked,
        "concepts_added": sorted({e["canonical"] for e in after} - {e["canonical"] for e in before}),
        "concepts_removed": sorted({e["canonical"] for e in before} - {e["canonical"] for e in after}),
        "canonical_changes": canonical_changes(before, after),
        "database": db.line(),
        # The weekly run note's map line reads these; absent without a map.
        **({"map_placed": len(concept_map.placed), "map_unplaced": len(concept_map.unplaced),
            "map_notes": concept_map.notes.line() if concept_map.notes else None}
           if concept_map.view is not None else {}),
        "failed": [*notes.failed, *hubs.failed, *(f"map note {n}" for n in (concept_map.notes.failed
                                                                           if concept_map.notes else [])), *([] if db.ok else [f"corpus database: {db.reason}"])],
    }
