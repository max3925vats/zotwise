"""The concepts and papers a summaries run reads, as the last render left them:
concepts.yaml, notenames.yaml, the corpus JSONs and the Zotero snapshot. Reads only.
"""

import json
import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import Config
from ..consolidate.inputs import label
from ..render.concepts import ConceptIndex, normalize
from ..eligibility import corpus_paths
from ..render.errors import RenderError
from ..render.hub_render import PaperRow
from ..render.hubs import collect_rows
from ..render.passes import INDEX_NAME, _load_yaml, load_notenames
from ..render.zotero_meta import load_snapshot, paper_view
from .keys import absorbed, key_moves

logger = logging.getLogger(__name__)


class LibraryError(Exception):
    """The inputs cannot be read: no render yet, or an index older than the JSONs."""


@dataclass(frozen=True)
class Paper:
    key: str
    label: str            # `Surname et al. Year`, made unique with the item key when two papers share it
    surname: str          # `Surname Year` link labels
    year: Optional[int]
    title: str
    note: str             # the paper note's filename (notenames.yaml)
    study_type: str
    core_finding: str
    comparison_to_prior: str
    extracted_at: str = ""   # source.extracted_at: a summary citing a re-extracted paper is due again


@dataclass(frozen=True)
class Concept:
    key: str
    canonical: str
    slug: str
    aliases: Tuple[str, ...]
    kinds: Tuple[str, ...]
    broader: Tuple[str, ...]
    narrower: Tuple[str, ...]
    related: Tuple[str, ...]
    papers: Tuple[str, ...]                     # item keys, oldest first
    used_as: Dict[str, Tuple[str, ...]] = field(default_factory=dict)   # item key -> phrases

    @property
    def count(self) -> int:
        return len(self.papers)


@dataclass
class Library:
    concepts: Dict[str, Concept]                # concept key -> concept
    papers: Dict[str, Paper]                    # every corpus paper by item key
    index: ConceptIndex

    @property
    def stamps(self) -> Dict[str, str]:
        """Item key -> extracted_at of every paper in the corpus."""
        return {k: p.extracted_at for k, p in self.papers.items()}

    def by_name(self, name: str) -> Optional[Concept]:
        canonical = self.index.resolve(name)
        return self.concepts.get(self.index.concept_key(canonical)) if canonical else None


def _year_order(p: Paper) -> Tuple[bool, int, str]:
    year = p.year if isinstance(p.year, int) else None
    return (year is None, year or 0, p.label)


def _extracted_at(record: Dict[str, Any]) -> str:
    source = record.get("source")
    at = source.get("extracted_at") if isinstance(source, dict) else None
    return at if isinstance(at, str) else ""


def _papers(paths: Sequence[Path], snapshot: Dict[str, Any], notenames: Dict[str, str]) -> Dict[str, Paper]:
    found: Dict[str, Paper] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except FileNotFoundError:
            # Moved away since the corpus was listed (a run in another window): left out of this read, as a
            # paper no longer in the corpus would be; the next read sees the corpus as it then is.
            logger.warning("%s: gone since the corpus was listed, left out", path.stem)
            continue
        view = paper_view(path.stem, record, snapshot)
        year = view.bib.get("year")
        found[path.stem] = Paper(
            key=path.stem, label=label(view.surnames, year), surname=view.surnames[0] if view.surnames else "Anonymous",
            year=year if isinstance(year, int) else None, title=view.bib.get("title") or "",
            note=notenames.get(path.stem, path.stem), study_type=record.get("study_type") or "",
            core_finding=" ".join(str(record.get("core_finding") or "").split()),
            comparison_to_prior=" ".join(str(record.get("comparison_to_prior") or "").split()),
            extracted_at=_extracted_at(record))
    counts: Dict[str, int] = {}
    for p in found.values():
        counts[p.label] = counts.get(p.label, 0) + 1
    # Two papers with one label get their item key added, as in the consolidate dossier.
    return {k: (replace(p, label=f"{p.label} [{k}]") if counts[p.label] > 1 else p)
            for k, p in found.items()}


def build_library(entries: List[Dict[str, Any]], rows: Dict[str, List[PaperRow]],
                  papers: Dict[str, Paper], index: ConceptIndex) -> Library:
    concepts: Dict[str, Concept] = {}
    for e in entries:
        carrying = rows.get(e["canonical"], [])
        order = sorted((papers[r.stem] for r in carrying if r.stem in papers), key=_year_order)
        key = index.concept_key(e["canonical"])
        concepts[key] = Concept(
            key=key, canonical=e["canonical"], slug=e.get("slug") or normalize(e["canonical"]).replace(" ", "-"),
            aliases=tuple(e.get("aliases") or []), kinds=tuple(e.get("kinds") or []),
            broader=tuple(sorted(e.get("broader") or [])), narrower=tuple(sorted(e.get("narrower") or [])),
            related=tuple(sorted(e.get("related") or [])), papers=tuple(p.key for p in order),
            used_as={r.stem: tuple(r.used_as) for r in carrying})
    return Library(concepts, papers, index)


def load_library(cfg: Config) -> Library:
    """Raises:
        LibraryError: No concepts.yaml yet, or JSONs the index does not cover (run `zotwise all` first)."""
    index_path = cfg.index_dir / INDEX_NAME
    if not index_path.exists():
        raise LibraryError(f"{index_path} missing: run `zotwise all` first")
    entries = _load_yaml(index_path) or []
    try:
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        # Only the papers in the corpus are summary inputs (a paper held out on its PDF is not).
        paths = corpus_paths(cfg, snapshot)
        notenames = load_notenames(cfg.index_dir)
        index = ConceptIndex(entries, cfg.layout)
        rows = collect_rows(paths, index, notenames, snapshot)
    except RenderError as exc:
        raise LibraryError(f"{exc}; run `zotwise all` first") from None
    return build_library(entries, rows, _papers(paths, snapshot, notenames), index)


def _concepts(lib: Library) -> list:
    return [(c.key, [c.canonical, *c.aliases], c.papers) for c in lib.concepts.values()]


def library_moves(stored: Mapping[str, Sequence[str]], lib: Library) -> Dict[str, str]:
    return key_moves(stored, _concepts(lib))


def library_merged(stored: Sequence[str], lib: Library) -> Dict[str, Tuple[str, ...]]:
    """Concept key -> the stored keys of the names it absorbed. Called once the rename moves are
    applied to the store as read, so a renamed key is already a current one."""
    return absorbed(stored, _concepts(lib))
