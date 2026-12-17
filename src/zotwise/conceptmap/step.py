"""The map inside every render: follow merges and renames, place new hubs without a model, save the map, then
give pass C each hub's `Map:` line and write the index notes. Never regroups and never starts a model.

Runs between the corpus database build and pass C, under the caller's library lock. With no map file yet it
does nothing, so a library without a map renders exactly as before.
"""

import logging
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ..config import Config
from ..eligibility import corpus_paths
from ..ingest.extract import utc_iso
from ..ingest.report import append_log
from ..related import cache
from ..related.embeddings import cache_revision
from ..related.profile import corpus_profiles
from ..render.concepts import ConceptIndex, normalize
from ..render.errors import RenderError
from ..render.passes import INDEX_NAME, _load_yaml
from ..render.zotero_meta import load_snapshot
from .inputs import MapInputs, read_inputs
from .meaning import NO_MODEL, Meaning, PaperVectors
from .model import ConceptMap
from .note_files import MapNotesReport, write_notes
from .notes import MapView, all_notes, hub_map_lines, view
from .place import Placed, follow_keys, place_new
from .store import load, save

logger = logging.getLogger(__name__)


def alias_lookup(index_dir: Path) -> Dict[str, str]:
    """Every normalized spelling in concepts.yaml (canonical and aliases) -> its concept key, after merges."""
    path = index_dir / INDEX_NAME
    entries = (_load_yaml(path) or []) if path.exists() else []
    index = ConceptIndex(entries)
    out: Dict[str, str] = {}
    for e in entries:
        key = index.concept_key(e["canonical"])
        for name in [e["canonical"], *(e.get("aliases") or [])]:
            out.setdefault(normalize(str(name)), key)
    return out


def paper_vectors(cfg: Config) -> PaperVectors:
    """Every corpus paper's cached Related profile vector, read from the embeddings cache only: nothing is embedded,
    no model is loaded or downloaded. A paper whose profile is not cached yet is simply absent."""
    if not cfg.embedding_model or not cfg.embedding_revision:
        return PaperVectors({}, NO_MODEL)
    start = time.monotonic()
    # The pass is an extra: a cache another run is writing, a damaged cache file or an unreadable profile costs the
    # render this pass, never the render itself.
    try:
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        profiles = corpus_profiles(corpus_paths(cfg, snapshot), snapshot)
        shas = {k: cache.profile_sha(t) for k, t in profiles.items()}
        conn = cache.open_readonly(cfg.embeddings_path)
        try:
            by_sha = cache.get_many(conn, cfg.embedding_model,
                                    cache_revision(cfg.embedding_model, cfg.embedding_revision), shas.values())
        finally:
            if conn is not None:
                conn.close()
    except (RenderError, OSError, sqlite3.Error, ValueError) as exc:
        return PaperVectors({}, f"map: second placement pass by meaning skipped: vectors unreadable "
                                f"({type(exc).__name__}: {exc})")
    vectors = {k: by_sha[s] for k, s in shas.items() if s in by_sha}
    logger.info("map: %d of %d paper profile vectors read from the cache in %.1fs", len(vectors), len(profiles),
                time.monotonic() - start)
    return PaperVectors(vectors)


def meaning_for(cfg: Config) -> Meaning:
    return Meaning(cfg.map_place_min_similarity, lambda: paper_vectors(cfg))


@dataclass
class MapStep:
    """What the map step did in one render."""

    view: Optional[MapView] = None
    placed: List[str] = field(default_factory=list)       # hubs given a group this render
    unplaced: List[str] = field(default_factory=list)     # hubs with no group after it
    new_unplaced: List[str] = field(default_factory=list)  # of those, hubs not unplaced before
    by_meaning: List[str] = field(default_factory=list)   # of `placed`, those placed by meaning
    saved: bool = False
    notes: Optional[MapNotesReport] = None

    def hub_lines(self) -> Dict[str, str]:
        return hub_map_lines(self.view)

    def line(self) -> str:
        if self.view is None:
            return "no concept map yet (zotwise map build)"
        notes = f"; notes: {self.notes.line()}" if self.notes is not None else ""
        return (f"{len(self.placed)} new hubs placed ({len(self.by_meaning)} by meaning), {len(self.unplaced)} "
                f"unplaced{notes}")


def current(cmap: ConceptMap, inputs: MapInputs, index_dir: Path, min_share: float,
            meaning: Optional[Meaning] = None) -> Tuple[ConceptMap, Placed]:
    """(the map after following keys and placing new hubs, the placement result). `meaning` turns on the second
    pass by meaning; each of its skip lines is logged once here."""
    followed = follow_keys(cmap, inputs, alias_lookup(index_dir))
    result = place_new(followed, inputs, min_share, meaning)
    for note in result.notes:
        logger.warning(note)
    return result.cmap, result


def prepare(cfg: Config, dry_run: bool = False) -> MapStep:
    """Follow keys, place new hubs and save the map (not under `dry_run`); the view pass C and the notes read.

    Raises:
        MapError: When the map file has a bad edit (the render stops before writing anything).
    """
    step = MapStep()
    cmap = load(cfg.map_path)
    if cmap is None:
        return step
    inputs = read_inputs(cfg.corpus_db_path, cfg.summary_min_papers)
    before = set(cmap.unplaced)
    new_map, result = current(cmap, inputs, cfg.index_dir, cfg.map_place_min_share, meaning_for(cfg))
    step.placed = list(result.placed)
    step.by_meaning = [p.key for p in result.by_meaning]
    step.unplaced = list(result.unplaced)
    step.new_unplaced = [k for k in result.unplaced if k not in before]
    if not dry_run:
        step.saved = save(cfg.map_path, new_map)
        # One line per render, which the weekly run note sums ("Map: N new hubs placed (M by meaning), K unplaced").
        append_log(cfg.data_dir / "run_log.jsonl", {
            "type": "map-place", "started": utc_iso(), "placed": step.placed, "by_meaning": step.by_meaning,
            "unplaced": len(step.unplaced), "new_unplaced": step.new_unplaced, "dropped": list(result.dropped)})
    step.view = view(new_map, inputs, cfg.map_dir)
    if step.placed or step.new_unplaced:
        logger.info("map: %d hub(s) placed (%d by meaning), %d unplaced (%d new)", len(step.placed),
                    len(step.by_meaning), len(step.unplaced), len(step.new_unplaced))
    return step


def write(cfg: Config, step: MapStep, dry_run: bool = False) -> MapStep:
    """Write the index notes for the prepared view; nothing without a map."""
    if step.view is not None:
        step.notes = write_notes(cfg.vault_root / cfg.map_dir, all_notes(step.view), dry_run)
    return step
