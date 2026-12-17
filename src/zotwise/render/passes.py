"""Pass A (index), pass B (render), pass C (hubs). The command line is zotwise.cli.

Each JSON is named by its Zotero item key. Pass A reads every JSON,
concepts_merges.yaml (if present) and the Zotero snapshot, and writes concepts.yaml,
notenames.yaml and concepts_review.tsv. Pass B reads, per note, only the input JSON,
the target note, concepts.yaml, notenames.yaml and the snapshot, and finds notes by
their `zotero_key`. Pass C reads the whole corpus, concepts.yaml and notenames.yaml
and writes only hubs.
"""

import copy
import csv
import hashlib
import json
import logging
import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Collection, Dict, Iterator, List, Mapping, Optional, TextIO, Tuple

from ruamel.yaml import YAML

from ..console import tracked
from ..checks.store import PaperOutcomes, for_extraction
from ..equations.store import Current as FillStore
from .corpus import Corpus, as_paths
from .concepts import ConceptIndex, build_entries, slugify
from .errors import RenderError
from .fields import check_coverage, check_item_shapes, coerce_null_lists
from ..refs.graph import RefsView
from .citations import CitationContext, corpus_bibs
from .frontmatter import machine_keys, merge
from .head import render_head
from .identity import NameInput, base_name, note_names
from .merges import LINK_LISTS, apply_absorbs, apply_links, load_merges, related_pairs
from .note_io import MACHINE_IDS, OPTIONAL_IDS, ParsedNote, check_generated, find_markers, insert_related, \
    new_note, parse, splice, write_if_changed
from .note_locate import apply_renames, find_notes, note_key, plan_renames
from .paths import DEFAULT_LAYOUT, VaultLayout
from .record_shape import shape_problem
from .related_block import RelatedContext, render_related
from .review_queue import HEADER, build_review_rows
from .tail import render_tail
from .zotero_meta import PaperView, Snapshot, paper_view

# checks/store.current_outcomes: item key -> (extracted_at checked, outcomes).
CheckOutcomes = Dict[str, Tuple[Optional[str], PaperOutcomes]]

logger = logging.getLogger("renderer")
INDEX_NAME, NOTENAMES_NAME, REVIEW_NAME = "concepts.yaml", "notenames.yaml", "concepts_review.tsv"


def _yaml_out() -> YAML:
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = None   # short lists inline
    yaml.width = 100_000
    yaml.allow_unicode = True
    # ruamel.yaml declares this attribute as None, so its hints reject the bool it accepts at run time.
    yaml.sort_base_mapping_type_on_output = False  # type: ignore[assignment]
    return yaml


def _name_input(view: PaperView) -> NameInput:
    return NameInput(view.item_key, view.surnames, view.bib.get("year"), view.bib.get("title") or "")


def paper_order(keys: List[str], snapshot: Snapshot) -> List[str]:
    """Paper order: Zotero date_added, then item key. A paper not in the snapshot has no
    date_added and sorts after every dated paper, in item key order."""
    def sort_key(key: str) -> Tuple[bool, str, str]:
        added = (snapshot.get(key) or {}).get("date_added")
        return (added is None, added or "", key)
    return sorted(keys, key=sort_key)


@dataclass
class PassBReport:
    """What pass B did, for the ingest run report."""

    rendered: int = 0
    changed: List[str] = field(default_factory=list)   # item keys whose note file changed
    renamed: int = 0
    failed: List[str] = field(default_factory=list)


def pass_a(corpus: Corpus, index_dir: Path, merges_path: Optional[Path] = None,
           snapshot: Optional[Snapshot] = None, held_out: Collection[str] = (),
           stand_ins: Optional[Mapping[str, dict]] = None) -> str:
    """Rebuild the index files from (every JSON, merges, snapshot) into index_dir. Writes no notes.

    `corpus` is a folder or the JSON paths, one per item key (render/corpus.py). Merge decisions are
    corpus-independent, so the caller passes the one data-dir copy; None means no merges.
    The snapshot feeds note filenames and the paper order; None means no Zotero metadata.
    `held_out` papers (out of the corpus, eligibility.py) get note names, since their notes still render, but
    no concept index entries.
    `stand_ins`: item key -> a record rebuilt from the corpus database, used for a paper whose JSON is missing
    from `corpus` or will not parse, so the paper keeps its note name and concepts until the file is fixed.
    """
    snapshot = snapshot or {}
    stand_ins = stand_ins or {}
    by_key = {p.stem: p for p in as_paths(corpus)}
    # The stem is the item key. Paper order fixes first_seen and the canonical tie-break.
    records: List[Tuple[str, dict]] = []
    # One file that will not parse, or whose fields have a shape this pass cannot read, fails alone: left out of the
    # index (so it gets no note name and no concept entries) and named, instead of stopping the pass for the whole
    # library. With a stand-in it is still named,
    # and its concepts stay, so no hub only it carried is deleted or parked meanwhile.
    unreadable: Dict[str, str] = {}
    kept: List[str] = []
    for key in paper_order(list(dict.fromkeys([*by_key, *stand_ins])), snapshot):
        path = by_key.get(key)
        record, why = _read_json(path, snapshot) if path is not None else (None, "")
        if record is None and key in stand_ins:
            record = stand_ins[key]
            kept.append(path.name if path is not None else f"{key}.json")
        elif record is None:
            assert path is not None
            unreadable[path.name] = why
            logger.error("pass A: skipped %s: %s", path.name, why)
            continue
        records.append((key, record))
    names = note_names([_name_input(paper_view(key, rec, snapshot)) for key, rec in records])
    merges = load_merges(merges_path) if merges_path is not None else []
    entries = build_entries([(k, r) for k, r in records if k not in held_out])
    extra_aliases = apply_absorbs(entries, merges)
    links = apply_links(entries, extra_aliases, merges)
    rows: List[Dict[str, Any]] = []
    for entry in sorted(entries.values(), key=lambda e: (e.canonical.casefold(), e.canonical)):
        aliases = {r for r in [*entry.raws, *extra_aliases.get(entry.key, [])] if r != entry.canonical}
        rows.append({
            "canonical": entry.canonical,
            "slug": slugify(entry.canonical),
            "aliases": sorted(aliases, key=lambda s: (s.casefold(), s)),
            "kinds": entry.kinds,
            "papers": len(entry.stems),
            # The item key replaced the citekey here. A merge target no paper
            # spells has no first paper; null, not invented.
            "first_seen": entry.stems[0] if entry.stems else None,
            # Each list only when pass 2 gave this entry one, so a corpus without links keeps its index.
            **{kind: names for kind, names in links.get(entry.key, {}).items() if names and kind in LINK_LISTS},
        })
    yaml = _yaml_out()
    index_dir.mkdir(parents=True, exist_ok=True)
    # Written beside and renamed into place, so a discovery command reading the index while ingest
    # renders never sees a half-written file. The bytes are as before.
    with _replacing(index_dir / INDEX_NAME) as fh:
        yaml.dump(rows, fh)
    with _replacing(index_dir / NOTENAMES_NAME) as fh:
        yaml.dump([{"item_key": k, "filename": n} for k, n in names.items()], fh)
    review = build_review_rows(entries, related_pairs(merges))
    with _replacing(index_dir / REVIEW_NAME, newline="") as fh:
        writer = csv.writer(fh, delimiter="\t", lineterminator="\n")
        writer.writerow(HEADER)
        writer.writerows(review)
    line = f"{len(rows)} concepts, {len(names)} note names, {len(merges)} merge entries, {len(review)} review pairs"
    if unreadable:
        line += f", {len(unreadable)} unreadable skipped ({', '.join(sorted(unreadable))})"
    if kept:
        line += f", {len(kept)} unreadable, concepts kept from the corpus database ({', '.join(sorted(kept))})"
    logger.info("pass A: %s", line)
    return line


def _read_json(path: Path, snapshot: Optional[Snapshot] = None) -> Tuple[Optional[dict], str]:
    """A corpus JSON as a mapping pass A can read, or None and why it cannot be one."""
    try:
        record = json.loads(path.read_bytes())
    except (OSError, ValueError) as exc:
        return None, f"cannot be read as JSON: {exc}"
    if not isinstance(record, dict):
        return None, "not a JSON object"
    why = shape_problem(path.stem, record, snapshot)
    if why is not None:
        return None, why
    return record, ""


_PARSED: Dict[str, Tuple[str, Any]] = {}   # resolved path -> (sha256 of the bytes, parsed content)


def _load_yaml(path: Path) -> Any:
    """An index file, parsed once per content: a run reads concepts.yaml and notenames.yaml in pass A's
    callers, the database build, pass B and pass C, and parsing them again each time was a cost at scale.
    Keyed by the file's bytes, so a rewritten file is parsed again (reading is cheap, parsing
    is not); each caller gets its own copy, so none can change what another reads."""
    if not path.exists():
        raise RenderError(f"{path.name} missing: run pass A (`index`) first")
    raw = path.read_bytes()
    digest, key = hashlib.sha256(raw).hexdigest(), str(path.resolve())
    held = _PARSED.get(key)
    if held is None or held[0] != digest:
        held = (digest, YAML(typ="safe", pure=True).load(raw.decode("utf-8")))
        _PARSED[key] = held
    return copy.deepcopy(held[1])


def load_notenames(index_dir: Path) -> Dict[str, str]:
    """Item key -> note filename without `.md`."""
    return {row["item_key"]: row["filename"] for row in _load_yaml(index_dir / NOTENAMES_NAME) or []}


def render_one(json_path: Path, note: Path, index: ConceptIndex, snapshot: Snapshot,
               citations: Optional[CitationContext] = None, related: Optional[RelatedContext] = None,
               loaded: Optional[Tuple[str, Any]] = None, fills: Optional[FillStore] = None,
               held: Optional[str] = None, checks: Optional[CheckOutcomes] = None) -> bool:
    """Render one note at `note`, its final path. Returns True if the file changed.

    `related` None (no model configured) leaves the related block out of new notes and
    untouched in existing ones. `loaded` is the note's frontmatter as pass B's scan parsed it; it is
    used only while the note still holds exactly that text.

    Raises:
        RenderError: To skip writing this note.
    """
    raw = json_path.read_bytes()
    record = json.loads(raw)
    key = json_path.stem
    record = check_record(record, key)
    view = paper_view(key, record, snapshot)
    # Zotero first, JSON second, field by field; bib.item_type and the rest stay the JSON's.
    shown = {**record, "bib": view.bib}
    keys = machine_keys(shown, view, raw)
    # The stored transcriptions of this extraction's null equations.
    source = record.get("source")
    at = str(source.get("extracted_at") or "") if isinstance(source, dict) else ""
    filled = fills.for_item(key, at) if fills is not None else None
    # The check outcomes of this extraction only (a stale check names old positions).
    checked = for_extraction(checks, key, at or None) if checks is not None else None
    blocks = {"head": render_head(shown, key, index, view, filled, held, checked),
              "tail": render_tail(shown, key, citations)}
    if related is not None:
        blocks["related"] = render_related(related, key)
    check_generated(blocks, note)
    current: Optional[str] = None
    if note.exists():
        parsed = parse(note, optional=OPTIONAL_IDS)
        current = parsed.text
        data = loaded[1] if loaded is not None and loaded[0] == parsed.frontmatter else None
        owner = (str(data["zotero_key"]) if data is not None and data.get("zotero_key") else None) \
            if data is not None else note_key(parsed.frontmatter)
        if owner != key:
            # Never write one paper into another's note, whatever the rename plan said.
            raise RenderError(f"{note.name} carries zotero_key {owner!r}, not {key!r}; not written")
        if "related" in blocks and "related" not in parsed.spans:
            # Insert the empty block once, then splice fills it like any other block.
            body = insert_related(parsed.body, "", note)
            parsed = ParsedNote(parsed.frontmatter, body, find_markers(body, note, MACHINE_IDS, OPTIONAL_IDS))
        content = splice(parsed, merge(parsed.frontmatter, keys, note, loaded=data), blocks, note)
    else:
        content = new_note(merge(None, keys, note), blocks["head"], blocks["tail"], blocks.get("related"))
    return write_if_changed(note, content, current)


def check_record(record: Dict[str, Any], key: str) -> Dict[str, Any]:
    """Pass B's field checks on one record; returns the copy pass B renders.

    Ingest calls this at classification too, so a JSON the renderer
    would refuse never enters the corpus.

    Raises:
        RenderError: Naming the field or item shape the renderer refuses.
    """
    source = record.get("source")
    # Every later check reads source as a mapping; anything else is refused here, naming the field.
    if source is not None and not isinstance(source, dict):
        raise RenderError(f"source is a {type(source).__name__}, not an object")
    record = coerce_null_lists(record, key)
    check_item_key(record, key)
    check_item_shapes(record, key)
    check_coverage(record)
    return record


def check_item_key(record: dict, key: str) -> None:
    """A 0.6.0 record's source.item_key must equal its filename's item key.

    Raises:
        RenderError: On a disagreement (hard error for this note). Absent or null is no claim.
    """
    claimed = (record.get("source") or {}).get("item_key")
    if claimed is not None and claimed != key:
        raise RenderError(f"source.item_key {claimed!r} disagrees with the filename's item key {key!r}")


def _wanted(paths: List[Path], notes: Path, names: Dict[str, str], snapshot: Snapshot
            ) -> Tuple[Dict[str, Path], Dict[str, str]]:
    """Item key -> the note path each paper renders to, and item key -> why a paper has none (its JSON,
    read to name a note notenames.yaml does not list, is unreadable); that paper fails alone."""
    wanted: Dict[str, Path] = {}
    unnamed: Dict[str, str] = {}
    for path in paths:
        name = names.get(path.stem)
        if name is None:
            try:
                record = json.loads(path.read_bytes())
            except (OSError, ValueError) as exc:
                unnamed[path.stem] = f"cannot be read as JSON: {type(exc).__name__}: {exc}"
                continue
            if not isinstance(record, dict):
                unnamed[path.stem] = "is not a JSON object"
                continue
            why = shape_problem(path.stem, record, snapshot)
            if why is not None:
                unnamed[path.stem] = why
                continue
            # Same policy as index-miss: render, log, never write the index from pass B.
            name = base_name(_name_input(paper_view(path.stem, record, snapshot)))
            logger.warning("notename-miss %s: not in %s, using %r unchecked for collisions",
                           path.stem, NOTENAMES_NAME, name)
        wanted[path.stem] = notes / f"{name}.md"
    return wanted, unnamed


def pass_b(corpus: Corpus, vault: Path, index_dir: Path, snapshot: Snapshot, refs: Optional[RefsView] = None,
           related: Optional[RelatedContext] = None, layout: VaultLayout = DEFAULT_LAYOUT,
           fills: Optional[FillStore] = None) -> int:
    """render_notes as an exit status: 1 when any note failed."""
    return 1 if render_notes(corpus, vault, index_dir, snapshot, refs, related, layout, fills).failed else 0


def render_notes(corpus: Corpus, vault: Path, index_dir: Path, snapshot: Snapshot,
                 refs: Optional[RefsView] = None, related: Optional[RelatedContext] = None,
                 layout: VaultLayout = DEFAULT_LAYOUT, fills: Optional[FillStore] = None,
                 held_out: Optional[Mapping[str, str]] = None, checks: Optional[CheckOutcomes] = None) -> PassBReport:
    """Render paper notes into <vault>/<paper folder>, renaming found notes to their wanted names first.
    `held_out` (eligibility.split) names the papers out of the corpus: their notes render with the held-out line.
    `checks` (checks/store.current_outcomes) are the row check outcomes, a render input.

    Raises:
        RenderError: When two notes share a zotero_key, or notes predate migrate-keys (whole pass).
    """
    paths = as_paths(corpus)
    notes = vault / layout.paper_dir
    index = ConceptIndex(_load_yaml(index_dir / INDEX_NAME) or [], layout)
    names = load_notenames(index_dir)
    wanted, unnamed = _wanted(paths, notes, names, snapshot)
    # The reference layer, read-only; None renders `Not resolved yet.` and no links.
    citations = CitationContext(refs, names, snapshot, corpus_bibs(paths), layout.paper_dir)
    scan = find_notes(notes)
    plan = plan_renames(wanted, scan)
    refused = apply_renames(plan.moves)
    plan.blocked.update(refused)
    report = PassBReport(renamed=len(plan.moves) - len(refused))
    for path in tracked(paths, "notes", lambda p: p.stem):
        try:
            if path.stem in unnamed:
                raise RenderError(unnamed[path.stem])
            if path.stem in plan.blocked:
                raise RenderError(f"cannot take note name: {plan.blocked[path.stem]}")
            if render_one(path, wanted[path.stem], index, snapshot, citations, related, scan.loaded.get(path.stem),
                          fills, (held_out or {}).get(path.stem), checks):
                report.changed.append(path.stem)
        except RenderError as exc:
            report.failed.append(path.name)
            logger.error("FAILED %s: %s", path.name, exc)
        except Exception as exc:  # any other per-note error fails this note only, like a RenderError
            report.failed.append(path.name)
            logger.error("FAILED %s: %s: %s", path.name, type(exc).__name__, exc)
    report.rendered = len(paths) - len(report.failed)
    logger.info("pass B: %d rendered, %d changed, %d renamed, %d failed",
                report.rendered, len(report.changed), report.renamed, len(report.failed))
    return report


@contextmanager
def _replacing(path: Path, newline: Optional[str] = None) -> Iterator[TextIO]:
    """A text file opened at a hidden name beside `path` and renamed over it once written (temp file and rename),
    removed when writing fails."""
    tmp = path.with_name(f".{path.name}.tmp")
    try:
        with tmp.open("w", encoding="utf-8", newline=newline) as fh:
            yield fh
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
