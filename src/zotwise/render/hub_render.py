"""Pass C, one hub: frontmatter keys, the `hub` machine block, the core finding cut.

Pure functions of (concepts.yaml row, carrying papers, briefing filename). No file access.
"""

import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

from .concepts import BUCKETS
from .identity import _safe, first_author_surname
from .md import cell, esc
from .note_io import begin, end
from .paths import DEFAULT_LAYOUT, VaultLayout
from .zotero_meta import PaperView

HUB_IDS = ("hub",)
HUB_TAG_PREFIX = "paper-concept/"
HUB_PERSIST = "<!-- PERSIST:BEGIN -->\n## Notes\n\n<!-- PERSIST:END -->"
HUB_KEYS = ("type", "canonical", "concept_key", "slug", "aliases", "kinds", "papers", "year_first", "year_last", "tags")
CUT_AT = 200
NO_PAPERS = "No paper in the corpus carries this concept."


@dataclass(frozen=True)
class PaperRow:
    """One paper carrying a concept, already deduped per paper."""

    stem: str                         # the item key
    note: str                         # the paper note's filename from notenames.yaml
    surname: str
    year: Optional[int]
    study_type: Optional[str]
    study_type_secondary: Optional[str]
    buckets: Tuple[str, ...]          # every bucket this paper used for the concept, bucket order
    core_finding: Optional[str]
    used_as: Tuple[str, ...] = ()     # this paper's distinct used_as phrases for the concept
    has_used_as: bool = False         # the record is skill 0.6.0 or later


def paper_row(stem: str, record: Dict[str, Any], buckets: List[str], note: str, view: PaperView,
              used_as: Sequence[str] = (), has_used_as: bool = False) -> PaperRow:
    """Label surname and year, and the Year column, Zotero first, JSON fallback,
    exactly as the note's name, so a hub never shows a different year from the note."""
    return PaperRow(
        stem=stem,
        note=note,
        # The same characters the note's filename drops, so a pipe or bracket in a surname cannot break the
        # table cell or the link; an emptied surname reads as the filename does.
        surname=_safe(view.surnames[0] if view.surnames else first_author_surname(record)).strip() or "Unknown",
        year=view.bib.get("year"),
        study_type=record.get("study_type"),
        study_type_secondary=record.get("study_type_secondary"),
        buckets=tuple(sorted(buckets, key=BUCKETS.index)),
        core_finding=record.get("core_finding"),
        used_as=tuple(used_as),
        has_used_as=has_used_as,
    )


def cut_core_finding(value: Optional[str]) -> str:
    """The core finding cut for the hub table, before escaping. Deterministic, no sentence detection.

    Collapse whitespace; 200 characters or fewer stays whole. Otherwise cut at the
    last space that leaves at most 200 characters, strip trailing punctuation and
    whitespace, append an ellipsis. With no such space, cut hard at 200.
    """
    text = " ".join((value or "").split())
    if len(text) <= CUT_AT:
        return text
    space = text.rfind(" ", 0, CUT_AT + 1)
    kept = text[:space] if space > 0 else text[:CUT_AT]
    while kept and (kept[-1].isspace() or unicodedata.category(kept[-1]).startswith("P")):
        kept = kept[:-1]
    return f"{kept}…"


def _sort_key(row: PaperRow) -> Tuple[bool, int, str, str]:
    # Year ascending with null years last, then surname, then stem, now the item key. A year
    # that is not an integer ("1999a" in a JSON) sorts with the null years rather than stopping the pass.
    year = row.year if isinstance(row.year, int) else None
    return (year is None, year or 0, row.surname, row.stem)


def _paper_cell(row: PaperRow, layout: VaultLayout) -> str:
    year = row.year if row.year is not None else "n.d."
    # A path link, as for concept links; the pipe is escaped because the link sits in a table cell.
    # The label is not escaped: wikilink construction is exempt.
    return f"[[{layout.paper_dir}/{row.note}\\|{row.surname} {year}]]"


def _study_type(row: PaperRow) -> str:
    if row.study_type_secondary:
        return cell(f"{row.study_type or ''} ({row.study_type_secondary})")
    return cell(row.study_type)


def papers_table(rows: List[PaperRow], layout: VaultLayout = DEFAULT_LAYOUT) -> str:
    """The table's columns, in order. `Used as` appears once any carrying paper is
    a 0.6.0 record, empty for the pre-0.6.0 rows; a hub of pre-0.6.0 papers only keeps five columns."""
    used_as = any(r.has_used_as for r in rows)
    if used_as:
        lines = ["| Paper | Year | Study type | Used as | Core finding | Tagged as |",
                 "| --- | --- | --- | --- | --- | --- |"]
    else:
        lines = ["| Paper | Year | Study type | Core finding | Tagged as |", "| --- | --- | --- | --- | --- |"]
    for row in sorted(rows, key=_sort_key):
        year = "" if row.year is None else str(row.year)
        used = f" {cell('; '.join(row.used_as))} |" if used_as else ""
        lines.append(f"| {_paper_cell(row, layout)} | {year} | {_study_type(row)} |{used} "
                     f"{esc(cut_core_finding(row.core_finding))} | {', '.join(row.buckets)} |")
    return "\n".join(lines)


def hub_aliases(entry: Dict[str, Any], file_stem: str) -> List[str]:
    """concepts.yaml aliases, plus the canonical name when the file uses the slug fallback."""
    aliases = list(entry.get("aliases") or [])
    if file_stem != entry["canonical"] and entry["canonical"] not in aliases:
        aliases.append(entry["canonical"])
    return aliases


def hub_keys(entry: Dict[str, Any], file_stem: str, rows: List[PaperRow], concept_key: str) -> Dict[str, Any]:
    """Machine-owned hub frontmatter in its fixed key order. `tags` is the machine part only."""
    years = [r.year for r in rows if isinstance(r.year, int)]
    kinds = list(entry.get("kinds") or [])
    return {
        "type": "paper-concept",
        "canonical": entry["canonical"],
        "concept_key": concept_key,
        "slug": entry.get("slug"),
        "aliases": hub_aliases(entry, file_stem),
        "kinds": kinds,
        "papers": entry.get("papers"),
        "year_first": min(years) if years else None,
        "year_last": max(years) if years else None,
        "tags": [f"{HUB_TAG_PREFIX}{k}" for k in kinds],
    }


def hub_block(entry: Dict[str, Any], file_stem: str, rows: List[PaperRow], briefing: Optional[str],
              layout: VaultLayout = DEFAULT_LAYOUT, connections: str = "", summary: str = "",
              map_line: str = "") -> str:
    """Content of the `hub` machine block. `map_line` is the hub's place in the concept map ('' for none), last
    of the label lines, so the reader can climb from any hub to its group; `connections` is the Connections
    section ('' for none), placed after the body lines; `summary` the stored Summary and Background
    ('' for none), after Connections; then the papers."""
    labels = []
    if entry.get("kinds"):
        # Empty only on an absorb_into target nothing folds into.
        labels.append(f"**Kinds:** {', '.join(entry['kinds'])}")
    aliases = hub_aliases(entry, file_stem)
    if aliases:
        labels.append(f"**Also written as:** {', '.join(esc(a) for a in aliases)}")
    if briefing is not None:
        # The one bridge to the briefing note: read from the filename list, never opened.
        labels.append(f"**See also:** [[{layout.briefing_dir}/{briefing}|{briefing}]] (briefing concept)")
    if map_line:
        labels.append(map_line)
    table = papers_table(rows, layout) if rows else NO_PAPERS
    parts = [f"# {esc(entry['canonical'])}", "\n".join(labels), connections, summary, f"## Papers ({len(rows)})", table]
    return "\n\n".join(p for p in parts if p)


def new_hub(frontmatter: str, block: str) -> str:
    """A fresh hub file: frontmatter, the one machine block, the persist zone."""
    inner = f"{block}\n" if block else ""
    return f"---\n{frontmatter}---\n\n{begin('hub')}\n{inner}{end('hub')}\n\n{HUB_PERSIST}\n"
