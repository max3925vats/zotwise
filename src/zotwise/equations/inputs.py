"""Batches and one session's inputs.

Equations are grouped by item, items in key order; a session holds at most 12 page images and 40 equations,
and an item's equations are split across sessions only when that item alone exceeds a limit. The inputs are
`equations.tsv` (one line per equation, no header: id, label, page image, defines, symbols) and
`pages/<ITEMKEY>_p<N>.png`, each page rendered once per session. Nothing else goes in.
"""

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Sequence, Tuple

from .due import Due, pages_of
from .pages import PageError, PageRenderer

MAX_PAGES = 12
MAX_EQUATIONS = 40
TSV = "equations.tsv"
PAGES = "pages"


def _fits(pages: int, equations: int) -> bool:
    return pages <= MAX_PAGES and equations <= MAX_EQUATIONS


def _split_item(item: List[Due]) -> List[List[Due]]:
    """One item over a limit: its equations in record order, cut where a limit would be passed."""
    pieces: List[List[Due]] = [[]]
    for d in item:
        trial = pieces[-1] + [d]
        if pieces[-1] and not _fits(len(pages_of(trial)), len(trial)):
            pieces.append([d])
        else:
            pieces[-1] = trial
    return pieces


def batches(due: Sequence[Due]) -> List[List[Due]]:
    """Sessions in run order. Items are packed whole into a session while both limits hold."""
    by_item: Dict[str, List[Due]] = {}
    for d in due:
        by_item.setdefault(d.eq.item_key, []).append(d)
    out: List[List[Due]] = []
    current: List[Due] = []
    for key in sorted(by_item):
        item = sorted(by_item[key], key=lambda d: d.eq.position)
        if not _fits(len(pages_of(item)), len(item)):
            if current:
                out.append(current)
                current = []
            pieces = _split_item(item)
            out += pieces[:-1]
            current = pieces[-1]
            continue
        trial = current + item
        if current and not _fits(len(pages_of(trial)), len(trial)):
            out.append(current)
            current = list(item)
        else:
            current = trial
    if current:
        out.append(current)
    return out


def _cell(value: str) -> str:
    """A TSV field: tabs and line breaks would break the line, so they become spaces."""
    return " ".join(str(value or "").split())


def tsv_line(d: Due) -> str:
    """id, label (empty when unnumbered), page image, defines, `symbol: meaning` pairs."""
    eq = d.eq
    symbols = " | ".join(f"{s}: {m}" if m else s for s, m in eq.symbols)
    return "\t".join(_cell(x) for x in (eq.id, eq.label if eq.numbered else "", d.image, eq.defines, symbols))


@dataclass
class Written:
    """What one batch's folder holds: the equations given to the session, and those left out because their
    page could not be rendered (they stay due)."""

    given: List[Due] = field(default_factory=list)
    page_failed: List[Tuple[Due, str]] = field(default_factory=list)
    pages: int = 0


def write_batch(folder: Path, group: Sequence[Due], render: PageRenderer) -> Written:
    """Render each page of the group once and write equations.tsv for the equations whose page rendered."""
    (folder / PAGES).mkdir(parents=True, exist_ok=True)
    failed: Dict[Tuple[str, int], str] = {}
    out = Written()
    pdf_of = {(d.eq.item_key, d.eq.page or 0): d.pdf for d in group}
    for key, page in pages_of(group):
        try:
            render(pdf_of[(key, page)], page, folder / PAGES / f"{key}_p{page}.png")
            out.pages += 1
        except PageError as exc:
            failed[(key, page)] = str(exc)
    for d in group:
        why = failed.get((d.eq.item_key, d.eq.page or 0))
        if why is None:
            out.given.append(d)
        else:
            out.page_failed.append((d, why))
    (folder / TSV).write_text("".join(tsv_line(d) + "\n" for d in out.given), encoding="utf-8")
    return out
