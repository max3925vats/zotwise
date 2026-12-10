"""Links on Key References and the Cited by section of a paper note.

Pure functions of the reference view (the `citations` table), notenames.yaml, the Zotero
snapshot and the corpus JSONs' bibs (read once by the caller, `corpus_bibs`). No network: pass B is
handed the view, read-only.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..refs.graph import Citer, RefsView
from .identity import NameInput, base_name
from .md import callout, esc
from .paths import PAPER_DIR
from .zotero_meta import Snapshot, paper_view

NOT_RESOLVED = "Not resolved yet."
NOT_CITED = "Not cited by any paper in the library."
SOURCES_BOTH = "Sources: OpenAlex reference lists and key citations."
SOURCES_KEY = "Sources: key citations only."


@dataclass(frozen=True)
class CitationContext:
    """`view` is None before any reference resolution has run for the corpus."""

    view: Optional[RefsView] = None
    notenames: Dict[str, str] = field(default_factory=dict)
    snapshot: Snapshot = field(default_factory=dict)
    # Item key -> the JSON's bib for extracted papers: a label falls back to it, field by field, for a
    # paper the snapshot lacks (such a paper renders from its JSON alone).
    bibs: Dict[str, Dict[str, Any]] = field(default_factory=dict)
    # The configured paper folder every note link points into.
    paper_dir: PurePosixPath = PAPER_DIR


def corpus_bibs(paths: Sequence[Path]) -> Dict[str, Dict[str, Any]]:
    """Item key -> `bib` of each corpus JSON that reads as an object."""
    out: Dict[str, Dict[str, Any]] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, ValueError):
            continue
        bib = record.get("bib") if isinstance(record, dict) else None
        if isinstance(bib, dict):
            out[path.stem] = bib
    return out


def _zotero(key: str) -> str:
    return f"zotero://select/library/items/{key}"


def reference_link(ctx: CitationContext, citing: str, reference_string: object) -> str:
    """At most one link after a verbatim reference, with its leading separator; '' for none."""
    if ctx.view is None:
        return ""
    cited, doi = ctx.view.link(citing, reference_string)
    if cited is not None and cited in ctx.notenames:
        # Wikilink construction is exempt from escaping.
        return f" · [[{ctx.paper_dir}/{ctx.notenames[cited]}|note]]"
    if cited is not None and cited in ctx.snapshot:
        return f" · [Zotero]({_zotero(cited)})"
    if doi:
        return f" · [doi](<https://doi.org/{doi}>)"
    return ""


def _label(ctx: CitationContext, key: str) -> Tuple[Optional[int], str]:
    """(year, `Surname et al. Year`): the note-name style without the title suffix."""
    view = paper_view(key, {"bib": ctx.bibs.get(key) or {}}, ctx.snapshot)
    year = view.bib.get("year")
    name = base_name(NameInput(key, view.surnames, year, ""))
    authors, _, shown_year = name.rpartition(" - ")
    return year, f"{authors} {shown_year}"


def paper_label(ctx: CitationContext, key: str) -> str:
    """`Surname et al. Year` for a library item (Cited by, reused by Related)."""
    return _label(ctx, key)[1]


def paper_link(ctx: CitationContext, key: str, label: str) -> str:
    """The note link, else a Zotero link marked `(not extracted)`. Reused by Related."""
    if key in ctx.notenames:
        return f"[[{ctx.paper_dir}/{ctx.notenames[key]}|{label}]]"
    return f"[{esc(label)}]({_zotero(key)}) (not extracted)"


def _line(ctx: CitationContext, citer: Citer, label: str) -> str:
    line = paper_link(ctx, citer.citing_key, label)
    if citer.relations:
        line += f" · key: *{esc(', '.join(citer.relations))}*"
    return line


def cited_by(ctx: CitationContext, key: str) -> str:
    """The Cited by section. Always renders: absence is a claim, and so is not having looked yet."""
    head = "## Cited by (in this library)"
    if ctx.view is None:
        return f"{head}\n\n{NOT_RESOLVED}"
    citers = ctx.view.cited_by.get(key, ())
    if not citers:
        return f"{head}\n\n{NOT_CITED}"
    labelled = [(_label(ctx, c.citing_key), c) for c in citers]
    # By year (undated last, as is a year that is not an integer), then label.
    labelled.sort(key=lambda x: (not isinstance(x[0][0], int), x[0][0] if isinstance(x[0][0], int) else 0, x[0][1]))
    lines: List[str] = [f"- {_line(ctx, c, label)}" for (_, label), c in labelled]
    # The OpenAlex layer counts once any listed citing item has an OpenAlex reference list.
    sources = SOURCES_BOTH if any(c.citing_key in ctx.view.has_list for c in citers) else SOURCES_KEY
    return f"{head}\n\n{callout('quote', f'Cited by ({len(citers)})', lines, collapsed=True)}\n\n{sources}"
