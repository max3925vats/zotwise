"""Pass C: concept hubs in the hub folder, one per concepts.yaml entry.

Corpus-wide only. Reads every JSON, concepts.yaml, notenames.yaml, existing hubs and
the vault's filename list. Writes only in the hub folder, the sparse hub folder and
_orphaned/. Never opens, writes,
moves or deletes anything in the briefing folder (VaultLayout).
"""

import json
import logging
import os
from collections import defaultdict
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Set, Tuple

from ruamel.yaml import YAML

from ..console import tracked
from .concepts import BUCKETS, ConceptIndex, concept_link, concept_name, concept_used_as, normalize
from .connections import connections_section, cooccurrence, often_with
from .corpus import Corpus, as_paths
from .errors import RenderError
from .fields import has_used_as
from .frontmatter import merge
from .hub_render import (HUB_IDS, HUB_PERSIST, HUB_TAG_PREFIX, PaperRow, hub_block,
                         hub_keys, new_hub, paper_row)
from .hub_orphans import HubReport, HubTexts, hub_files, is_foreign, orphans
from .identity import fold
from .note_io import (check_generated, parse, splice,
                      split_frontmatter, write_if_changed)
from .paths import DEFAULT_LAYOUT, VaultLayout, check_paths
from .record_shape import shape_problem
from .summary_block import CiteTarget, SummaryContext, hub_summary, link_for
from .zotero_meta import Snapshot, paper_view

logger = logging.getLogger(__name__)


def collect_rows(paths: List[Path], index: ConceptIndex, notenames: Dict[str, str],
                 snapshot: Snapshot, skipped: Optional[Dict[str, str]] = None,
                 stand_ins: Optional[Mapping[str, Dict[str, Any]]] = None) -> Dict[str, List[PaperRow]]:
    """Canonical name -> carrying papers, resolved with pass B's own resolver.

    `skipped` given: a JSON that will not parse is left out and recorded there (file name -> why), as pass A
    leaves it out of the index; otherwise it raises. `stand_ins`: item key -> the record pass A used for a
    paper whose JSON is not in `paths` or will not parse, so its rows match the index pass A wrote.

    Raises:
        RenderError: On any raw concept that does not resolve, or a JSON with no note name
            (either way the index is older than the JSONs), or a JSON that will not parse unless skipped.
    """
    rows: Dict[str, List[PaperRow]] = defaultdict(list)
    unresolved: List[str] = []
    stand_ins = stand_ins or {}
    if skipped is not None:
        # Pass A gave an unreadable JSON no note name, so only those need reading here; a named one that
        # broke since pass A is caught as it is read below.
        for path in [p for p in paths if p.stem not in notenames]:
            why = _unreadable(path, snapshot)
            if why is not None:
                skipped[path.name] = why
        paths = [p for p in paths if p.name not in skipped]
    unnamed = [p.stem for p in paths if p.stem not in notenames]
    if unnamed:
        raise RenderError(f"pass C: {len(unnamed)} JSON(s) not in notenames.yaml, run pass A: {', '.join(unnamed[:10])}")
    sources: List[Tuple[str, Any]] = [(p.stem, p) for p in paths]
    sources += [(k, None) for k in stand_ins if k not in {p.stem for p in paths} and k in notenames]
    for stem, path in sources:
        try:
            record = json.loads(path.read_bytes()) if path is not None else stand_ins[stem]
        except FileNotFoundError:
            # A discovery command (triage's hub list) reads this while ingest may move a JSON aside;
            # one gone mid-read is skipped and logged. Under the library lock nothing moves a JSON meanwhile.
            logger.warning("pass C: %s disappeared while being read; skipped", path.name)
            continue
        except ValueError as exc:   # JSONDecodeError and UnicodeDecodeError are both ValueErrors
            if stem in stand_ins:
                record = stand_ins[stem]
            elif skipped is None:
                raise RenderError(f"pass C: {path.name} is not readable JSON: {exc}") from exc
            else:
                skipped[path.name] = f"cannot be read as JSON: {exc}"
                continue
        if not isinstance(record, dict) and stem in stand_ins:
            record = stand_ins[stem]
        elif not isinstance(record, dict) and skipped is not None:
            skipped[path.name] = "not a JSON object"
            continue
        # A field of the wrong shape is treated as pass A treats it: the stand-in when there is one, else skipped
        # and named, never a stop for every hub.
        why = shape_problem(stem, record, snapshot) if path is not None else None
        if why is not None and stem in stand_ins:
            record = stand_ins[stem]
        elif why is not None and skipped is not None:
            skipped[path.name] = why
            continue
        elif why is not None:
            raise RenderError(f"pass C: {path.name}: {why}")
        concepts = record.get("concepts") or {}
        buckets: Dict[str, List[str]] = {}
        phrases: Dict[str, List[str]] = {}
        for bucket in BUCKETS:
            for item in concepts.get(bucket) or []:
                raw = concept_name(item)
                if not normalize(raw):
                    continue   # pass A and pass B skip these too
                canonical = index.resolve(raw)
                if canonical is None:
                    unresolved.append(f"{stem}: {raw!r}")
                    continue
                used = buckets.setdefault(canonical, [])
                if bucket not in used:
                    used.append(bucket)
                # Every distinct phrase this paper gave the concept, bucket order.
                said = phrases.setdefault(canonical, [])
                phrase = concept_used_as(item)
                if phrase and phrase not in said:
                    said.append(phrase)
        view = paper_view(stem, record, snapshot)
        for canonical, used in buckets.items():
            rows[canonical].append(paper_row(stem, record, used, notenames[stem], view,
                                             phrases.get(canonical, []), _is_0_6_0(record)))
    if unresolved:
        raise RenderError(f"pass C: {len(unresolved)} raw concept(s) not in concepts.yaml, run pass A: "
                          + "; ".join(unresolved[:10]))
    return rows


def _unreadable(path: Path, snapshot: Optional[Snapshot] = None) -> Optional[str]:
    """Why a JSON cannot be read as a JSON object the passes can read, or None when it can (or is gone, which the
    read skips)."""
    try:
        record = json.loads(path.read_bytes())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as exc:
        return f"cannot be read as JSON: {exc}"
    if not isinstance(record, dict):
        return "not a JSON object"
    return shape_problem(path.stem, record, snapshot)


def _is_0_6_0(record: Dict[str, Any]) -> bool:
    # Pass B rejects a record whose version does not parse; pass C only needs to know
    # whether the record can carry used_as, and one that cannot be read cannot.
    try:
        return has_used_as(record)
    except RenderError:
        return False


def check_counts(entries: List[Dict[str, Any]], rows: Dict[str, List[PaperRow]]) -> None:
    """Every entry's paper count must equal `papers` in concepts.yaml."""
    bad = [f"{e['canonical']!r}: index {e.get('papers')}, found {len(rows.get(e['canonical'], []))}"
           for e in entries if len(rows.get(e["canonical"], [])) != e.get("papers")]
    if bad:
        raise RenderError(f"pass C: paper count mismatch on {len(bad)} entr(ies), run pass A: " + "; ".join(bad[:10]))


def file_stems(entries: List[Dict[str, Any]], index: ConceptIndex) -> Dict[str, str]:
    """Canonical -> hub file stem; two entries sharing a stem under casefold is a hard error."""
    stems: Dict[str, str] = {}
    seen: Dict[str, str] = {}
    for entry in entries:
        stem = index.hub_stem(entry["canonical"])
        other = seen.get(fold(stem))
        if other is not None:
            raise RenderError(f"pass C: {entry['canonical']!r} and {other!r} both map to hub file {stem!r}")
        seen[fold(stem)] = entry["canonical"]
        stems[entry["canonical"]] = stem
    return stems


def vault_listing(vault: Path, layout: VaultLayout = DEFAULT_LAYOUT) -> Dict[str, List[str]]:
    """Casefolded basename -> vault-relative .md paths, outside the briefing folder. Names only."""
    listing: Dict[str, List[str]] = defaultdict(list)
    briefing = (vault / layout.briefing_dir).resolve()
    for root, dirs, files in os.walk(vault):
        # Dot folders (.obsidian, .trash) are invisible to Obsidian's link resolution.
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and (Path(root) / d).resolve() != briefing)
        for name in files:
            if name.endswith(".md"):
                listing[fold(name[:-3])].append((Path(root) / name).relative_to(vault).as_posix())
    return listing


def name_taken(names: List[str], target: str, old: Optional[str]) -> bool:
    """True when a file other than the hub itself already holds the filename `target`.

    `names` are paths across both hub folders, which share one set of filenames, so only
    their last part is compared. Names equal under NFC and casefold are one path on macOS, so they
    all count; the hub's own file, at exactly `old`, does not. On a case-sensitive volume `Foo.md` and
    `foo.md` are both present, and a case-only rename of `Foo.md` onto `foo.md` is then refused, not
    an overwrite.
    """
    return any(fold(n.rsplit("/", 1)[-1]) == fold(target) and n != old for n in names)


def _render_hub(entry: Dict[str, Any], stem: str, rows: List[PaperRow], briefing: Optional[str],
                existing: Optional[Path], target: Path, concept_key: str, read: Callable[[Path], str],
                layout: VaultLayout = DEFAULT_LAYOUT, connections: str = "", summary: str = "",
                map_line: str = "") -> str:
    keys = hub_keys(entry, stem, rows, concept_key)
    block = hub_block(entry, stem, rows, briefing, layout, connections, summary, map_line)
    check_generated({"hub": block}, target)
    if existing is None:
        return new_hub(merge(None, keys, target, HUB_TAG_PREFIX, ()), block)
    parsed = parse(existing, HUB_IDS, text=read(existing))
    fm = merge(parsed.frontmatter, keys, existing, HUB_TAG_PREFIX, ())
    return splice(parsed, fm, {"hub": block}, existing, HUB_PERSIST, "hub")


def _stored_key(path: Path, read: Callable[[Path], str]) -> Optional[str]:
    """`concept_key` from a hub's frontmatter; None when absent or unreadable (a legacy hub,
    a hand-made note, or a broken file, which the later parse reports in its own terms)."""
    try:
        frontmatter, _ = split_frontmatter(read(path), path)
        data = YAML(typ="safe", pure=True).load(frontmatter) or {}
    except Exception:  # RenderError, OSError, or one of ruamel's several error types
        return None
    value = data.get("concept_key") if isinstance(data, dict) else None
    return value if isinstance(value, str) and value else None


def _spellings(entry: Dict[str, Any]) -> Set[str]:
    """The normalized form of every spelling the entry carries (canonical and aliases), each
    also without a trailing s, as canonicalization strips it. So a hub keyed by a singular is still found after the
    singular's last paper leaves and the entry's key becomes the plural."""
    forms = set()
    for name in [entry["canonical"], *(entry.get("aliases") or [])]:
        norm = normalize(str(name))
        forms.add(norm)
        if norm.endswith("s"):
            forms.add(norm[:-1])
    return forms


def _pick(candidates: List[Path], stem: str) -> Optional[Path]:
    # Two hubs with one key (a copied file): the one already at the entry's filename wins,
    # else the first by name; the other is left an orphan.
    at_name = [p for p in candidates if fold(p.stem) == fold(stem)]
    pick = at_name or candidates
    return pick[0] if pick else None


def match_hubs(files: List[Path], entries: List[Dict[str, Any]], index: ConceptIndex,
               stems: Dict[str, str], read: Callable[[Path], str]) -> Dict[str, Optional[Path]]:
    """canonical -> its existing hub file, among `files` (both hub folders). By
    `concept_key` first; then, for an entry still without a hub, by a hub whose key is the normalized
    form of a spelling the entry carries (and of no other entry's); then by filename under NFC and
    casefold, only among hubs that carry no key (written before the key existed). Unmatched files are
    orphans."""
    keyed: Dict[str, List[Path]] = defaultdict(list)
    legacy: Dict[str, Path] = {}
    for path in files:
        key = _stored_key(path, read)
        if key is None:
            legacy[fold(path.stem)] = path
        else:
            keyed[key].append(path)
    found: Dict[str, Optional[Path]] = {}
    claimed: Set[Path] = set()
    for entry in entries:
        pick = _pick(keyed.get(index.concept_key(entry["canonical"]), []), stems[entry["canonical"]])
        found[entry["canonical"]] = pick
        if pick is not None:
            claimed.add(pick)
    waiting = [e for e in entries if found[e["canonical"]] is None]
    owners: Dict[str, Set[str]] = defaultdict(set)
    for entry in waiting:
        for form in _spellings(entry):
            owners[form].add(entry["canonical"])
    for entry in waiting:
        forms = sorted(f for f in _spellings(entry) if len(owners[f]) == 1)
        candidates = sorted({p for f in forms for p in keyed.get(f, []) if p not in claimed})
        pick = _pick(candidates, stems[entry["canonical"]])
        if pick is None:
            pick = legacy.get(fold(stems[entry["canonical"]]))
        found[entry["canonical"]] = pick
        if pick is not None:
            claimed.add(pick)
    return found


def _write_hubs(vault: Path, entries: List[Dict[str, Any]], rows: Dict[str, List[PaperRow]],
                stems: Dict[str, str], found: Dict[str, Optional[Path]], index: ConceptIndex,
                names: List[str], dry_run: bool, report: HubReport, read: Callable[[Path], str],
                layout: VaultLayout = DEFAULT_LAYOUT,
                often: Optional[Dict[str, List[Tuple[str, int]]]] = None,
                summaries: Optional[SummaryContext] = None, map_lines: Optional[Dict[str, str]] = None) -> None:
    """`names` is both hub folders' top level, as vault-relative paths, as it stands after the orphans
    went (under --dry-run, as it would stand), kept current through the renames and moves, so a dry run
    refuses exactly what a real run does."""
    briefing_dir = vault / layout.briefing_dir
    briefing = {fold(p.stem): p.stem for p in sorted(briefing_dir.glob("*.md"))} if briefing_dir.is_dir() else {}
    listing = vault_listing(vault, layout)
    names = list(names)
    # A summary citation links to the paper's note, labelled `Surname Year`.
    cite = link_for({r.stem: CiteTarget(r.note, f"{r.surname} {r.year if r.year is not None else 'n.d.'}")
                     for rs in rows.values() for r in rs}, layout.paper_dir.as_posix())
    for entry in tracked(entries, "hubs"):
        stem = stems[entry["canonical"]]
        # The one path function decides the folder; a hub found in the other folder moves.
        rel = index.hub_path(entry["canonical"]).as_posix()
        target = vault / rel
        old = found[entry["canonical"]]
        old_rel = old.relative_to(vault).as_posix() if old is not None else None
        see_also = briefing.get(fold(stem))
        if see_also is not None:
            report.see_also.append(stem)
        for other in listing.get(fold(stem), []):
            # The hub's own file, where it is now or where it is going, is not a shadow.
            if fold(other) not in (fold(rel), fold(old_rel or "")):
                report.shadowed.append(f"{stem} <- {other}")
                logger.warning("hub-shadowed %s: also %s", stem, other)
        if old is not None and is_foreign(old, read):
            # A hand-made note holds the name a live entry needs. Its concept would get no hub
            # and every paper link would land on your note, so the run fails until it is renamed.
            report.failed.append(stem)
            logger.error("FAILED hub %s: %s has no hub block and holds a live hub's name; rename it", stem, old.name)
            continue
        if name_taken(names, target.name, old_rel):
            # Another file holds this name (an orphan blocked from parking, or another entry's
            # hub not yet renamed away). Writing would overwrite it, so this hub fails instead.
            report.failed.append(stem)
            logger.error("FAILED hub %s: %s is taken by another file", stem, target.name)
            continue
        try:
            section = connections_section(entry, (often or {}).get(entry["canonical"], []),
                                          lambda name: concept_link(index, name, name))
            key = index.concept_key(entry["canonical"])
            carrying = rows.get(entry["canonical"], [])
            content = _render_hub(entry, stem, carrying, see_also, old, target, key, read, layout, section,
                                  hub_summary(summaries, key, [r.stem for r in carrying], cite),
                                  (map_lines or {}).get(key, ""))
        except RenderError as exc:
            report.failed.append(stem)
            logger.error("FAILED hub %s: %s", stem, exc)
            continue
        except Exception as exc:  # any other per-hub error fails this hub only, not the pass
            report.failed.append(stem)
            logger.error("FAILED hub %s: %s: %s", stem, type(exc).__name__, exc)
            continue
        if old is not None and old_rel is not None and old_rel != rel:
            if old.parent != target.parent:
                # The concept crossed the sparse threshold. A move, like a rename in place, and a
                # move with a spelling change is one move.
                report.moved.append(f"{old_rel} -> {rel}")
                logger.info("%shub-moved %s -> %s", "dry-run " if dry_run else "", old_rel, rel)
            else:
                # Same hub, new name: a capitalization change or a canonical spelling change found by
                # concept_key. Every byte outside the machine block is kept.
                report.renamed.append(f"{old.name} -> {target.name}")
                logger.info("%shub-rename %s -> %s", "dry-run " if dry_run else "", old.name, target.name)
            names.remove(old_rel)
            if not dry_run:
                target.parent.mkdir(parents=True, exist_ok=True)
                os.rename(old, target)
        if old_rel != rel:
            names.append(rel)
        if dry_run:
            current = read(old) if old is not None else None
            if current != content:
                report.written.append(stem)
                logger.info("dry-run write %s", target.name)
        elif write_if_changed(target, content, read(old) if old is not None else None):
            report.written.append(stem)


def pass_c(corpus: Corpus, vault: Path, entries: List[Dict[str, Any]], notenames: Dict[str, str],
           snapshot: Optional[Snapshot] = None, dry_run: bool = False,
           layout: VaultLayout = DEFAULT_LAYOUT, summaries: Optional[SummaryContext] = None,
           map_lines: Optional[Dict[str, str]] = None,
           stand_ins: Optional[Mapping[str, Dict[str, Any]]] = None) -> HubReport:
    """Render every hub, then handle orphans. Whole-pass checks run before anything is written.
    `summaries` is the stored text; None renders no Summary section. `map_lines`: concept key -> the hub's
    line in the concept map (none without a map). `stand_ins`: as pass A was given them."""
    check_paths(vault, layout)
    index = ConceptIndex(entries, layout)
    skipped: Dict[str, str] = {}
    rows = collect_rows(as_paths(corpus), index, notenames, snapshot or {}, skipped, stand_ins)
    for name, why in sorted(skipped.items()):
        logger.error("pass C: skipped %s: %s", name, why)
    check_counts(entries, rows)
    stems = file_stems(entries, index)
    report = HubReport(total=len(entries))
    read = HubTexts()
    found = match_hubs(hub_files(vault, layout), entries, index, stems, read)
    freed = orphans(vault, {p for p in found.values() if p is not None}, index, dry_run, report, read, layout)
    names = [(folder / n).as_posix() for folder in layout.hub_folders if (vault / folder).is_dir()
             for n in sorted(os.listdir(vault / folder)) if (folder / n).as_posix() not in freed]
    # Often with: shared papers after merges, from the same resolved rows the tables use.
    often = often_with(cooccurrence({c: [r.stem for r in rs] for c, rs in rows.items()}))
    if summaries is not None:
        summaries = summaries.resolved([(index.concept_key(e["canonical"]), [e["canonical"], *(e.get("aliases") or [])],
                                         [r.stem for r in rows.get(e["canonical"], [])]) for e in entries])
    _write_hubs(vault, entries, rows, stems, found, index, names, dry_run, report, read, layout, often, summaries,
                map_lines)
    logger.info("pass C%s: %d hubs, %d written, %d renamed, %d moved, %d orphans deleted, %d parked, %d blocked, "
                "%d failed, %d foreign, %d see-also, %d shadowed", " (dry run)" if dry_run else "", report.total,
                len(report.written), len(report.renamed), len(report.moved), len(report.deleted), len(report.parked),
                len(report.blocked), len(report.failed), len(report.foreign), len(report.see_also),
                len(report.shadowed))
    return report
