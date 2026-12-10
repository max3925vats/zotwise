"""MACHINE id=tail block: exhibits, what was not extracted, key references and Cited by."""

import logging
import re
from typing import Any, Dict, List, Optional, Tuple

from .citations import CitationContext, cited_by, reference_link
from .md import callout, cell, esc, text

logger = logging.getLogger(__name__)

KIND_ORDER: Tuple[Tuple[str, str], ...] = (("figure", "Figures"), ("table", "Tables"), ("scheme", "Schemes"))
_NUM = re.compile(r"(\d+)([A-Za-z]*)")


def _exhibit_sort_key(label: Optional[str]) -> Tuple[int, int, str, str]:
    """Numeric sort on the exhibit number; unnumbered labels go last, then by raw text."""
    match = _NUM.search(label or "")
    if not match:
        return (1, 0, "", label or "")
    return (0, int(match.group(1)), match.group(2), label or "")


def _exhibits(r: Dict[str, Any], citekey: str) -> str:
    """Exhibits. Always renders: absent and empty each get one explicit line."""
    if "exhibits" not in r:
        return "## Exhibits\n\nExhibits were not recorded at this skill version."
    items = r.get("exhibits") or []
    if not items:
        return "## Exhibits\n\nNo figures, tables or schemes recorded."
    groups: Dict[str, List[Dict[str, Any]]] = {}
    for ex in items:
        groups.setdefault(text(ex.get("kind")) or "unknown", []).append(ex)
    known = [k for k, _ in KIND_ORDER]
    extra = sorted(k for k in groups if k not in known)
    if extra:
        logger.warning("exhibits in %s with unexpected kind(s) %s, rendered after schemes", citekey, extra)
    callouts = []
    for kind, title in [*KIND_ORDER, *((k, esc(k.capitalize())) for k in extra)]:
        rows = sorted(groups.get(kind, []), key=lambda e: _exhibit_sort_key(e.get("label")))
        if not rows:
            continue
        # Where is its own column: evidence_location carries page and section, too long for the # cell.
        lines = ["| # | Shows | Stated finding | Where |", "|---|---|---|---|"]
        for ex in rows:
            match = _NUM.search(text(ex.get("label")) or "")
            num = match.group(0) if match else cell(ex.get("label"))
            lines.append(
                f"| {num} | {cell(ex.get('shows'))} | {cell(ex.get('finding'))} | {cell(ex.get('evidence_location'))} |"
            )
        callouts.append(callout("abstract", f"{title} ({len(rows)})", lines, collapsed=True))
    return "## Exhibits\n\n" + "\n\n".join(callouts)


def _unextractable(r: Dict[str, Any]) -> str:
    """Not extracted. Always renders: an omitted section would read as "nothing left out"."""
    quality = r.get("quality") or {}
    if "unextractable" not in quality:
        return "## Not extracted\n\nNot recorded at this skill version."
    items = quality.get("unextractable") or []
    if not items:
        return "## Not extracted\n\nNothing was recorded as unextractable."
    lines = ["| What | Where | Reason |", "|---|---|---|"]
    lines += [f"| {cell(x.get('what'))} | {cell(x.get('where'))} | {cell(x.get('reason'))} |" for x in items]
    return "## Not extracted\n\n" + callout("abstract", f"Not extracted ({len(items)})", lines, collapsed=True)


def _references(r: Dict[str, Any], citekey: str, ctx: CitationContext) -> str:
    """Key References. Always renders. relation plus citing_sentence: a claim and the text
    that checks it. At most one link after each reference."""
    if "key_citations" not in r:
        return "## Key References\n\nNot recorded at this skill version."
    cites = r.get("key_citations") or []
    if not cites:
        return "## Key References\n\nNo key citations recorded."
    lines: List[str] = []
    for i, c in enumerate(cites):
        if i:
            lines.append("")
        marker = text(c.get("ref_marker"))
        # reference_string and citing_sentence are verbatim: never stripped, tidied or
        # reflowed. Escaping is not a change to them: it makes what displays match the page.
        ref = c.get("reference_string")
        line = " ".join(x for x in (f"**[{esc(marker)}]**" if marker else None, esc(ref)) if x)
        lines.append(line + reference_link(ctx, citekey, ref))
        # relation labels the citing sentence line, the claim beside the text that checks it.
        relation, sentence = text(c.get("relation")), c.get("citing_sentence")
        quote = f'"{esc(sentence)}"' if sentence else None
        # The colon belongs to the quote; with no citing sentence it is dropped with it.
        label = (f"*{esc(relation)}:*" if quote else f"*{esc(relation)}*") if relation else None
        if label or quote:
            lines.append(" ".join(x for x in (label, quote) if x))
    return "## Key References\n\n" + callout("abstract", f"Key references ({len(cites)})", lines, collapsed=True)


def render_tail(r: Dict[str, Any], citekey: str, ctx: Optional[CitationContext] = None) -> str:
    ctx = ctx or CitationContext()
    return "\n\n".join((_exhibits(r, citekey), _unextractable(r), _references(r, citekey, ctx),
                        cited_by(ctx, citekey)))
