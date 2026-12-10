"""MACHINE id=head block: the body of a paper note from its source line to its last extracted section."""

import logging
from typing import Any, Dict, List, Optional

from ..checks.quotes import FLAGGED, NOT_VERIFIABLE
from ..checks.store import PaperOutcomes
from ..equations.store import LOW, MEDIUM, Fill
from .concepts import ConceptIndex, render_concepts
from .fields import has_used_as
from .labels import assign_labels, resolve_derived_from, table_link
from .md import bullets, callout, cell, code_span, esc, etext, heading, section, text
from .zotero_meta import PaperView

logger = logging.getLogger(__name__)

SI_TEXT = {
    "included": "included",
    "referenced_not_in_file": "referenced_not_in_file",
    "none_referenced": "none_referenced",
}


def supporting_information(record: Dict[str, Any]) -> str:
    """Frontmatter value. Absent (every 0.4.4 note) and null both mean `unknown`."""
    value = (record.get("source") or {}).get("supporting_information")
    return "unknown" if value is None else str(value)


NOT_IN_ZOTERO = "> [!warning] This paper is no longer in the Zotero library."
# The line for a paper held out of the corpus on its PDF.
PDF_HELD_OUT = ("> [!warning] This paper's PDF is missing or has changed since it was extracted; it is left out of "
                "hubs, related works and summaries until extracted again.")


def zotero_links(view: PaperView) -> str:
    """The Zotero and PDF links. The PDF link needs the attachment key, which an item gone from Zotero lacks."""
    links = [f"[Open in Zotero](zotero://select/library/items/{view.item_key})"]
    if view.attachment_key:
        links.append(f"[Open PDF](zotero://open-pdf/library/items/{view.attachment_key})")
    return " · ".join(links)


def source_line(record: Dict[str, Any], view: Optional[PaperView] = None) -> str:
    bib, src = record.get("bib") or {}, record.get("source") or {}
    authors = ", ".join(esc(a) for a in bib.get("authors") or [] if a)
    venue_year = ", ".join(x for x in (
        f"*{etext(bib.get('venue'))}*" if text(bib.get("venue")) else None, etext(bib.get("year")),
    ) if x)
    doi = text(bib.get("doi"))
    parts = [p for p in (authors, venue_year) if p]
    first = ". ".join(parts)
    if doi:
        # Link text is display and escaped; the URL target is link construction and is not.
        # Angle brackets keep a target containing ")" (common in DOIs) from ending the link.
        link = f"[{esc(doi)}](<https://doi.org/{doi}>)"
        first = f"{first}. {link}" if first else link
    elif first:
        first += "."
    si = supporting_information(record)
    if si == "unknown":
        # Absent (0.4.4) and null (0.5.2 skill failure) share one neutral wording.
        si_text = "not recorded"
    else:
        si_text = esc(SI_TEXT.get(si, si))
        if si not in SI_TEXT:
            logger.warning("unexpected supporting_information value %r, rendered verbatim", si)
    pages = etext(src.get("pages"))
    second = f"{pages} pages. " if pages else ""
    second += f"Supporting information: {si_text}."
    if view is not None:
        second += f" {zotero_links(view)}"
    return "\n".join(x for x in (first, second) if x)


def _takeaways(r: Dict[str, Any]) -> Optional[str]:
    insight, falsify = etext(r.get("actionable_insights")), etext(r.get("what_would_falsify"))
    if not insight and not falsify:
        return None
    lines: List[str] = []
    if insight:
        lines.append(insight)
    if falsify:
        lines.extend(["", f"**Would falsify:** {falsify}"] if insight else [f"**Would falsify:** {falsify}"])
    return "## Takeaways\n\n" + callout("tip", "Derived during extraction, not stated by the paper", lines)


def _param_item(item: Any) -> Optional[str]:
    """One key_parameters or materials_systems bullet.

    Main case (0.5.1+): {name, value, units, note} -> `**name:** value units (note)`.
    Legacy (0.4.4): strings render as-is, and object keys outside the 0.5.1
    shape (control, box, source) are appended as `key: value`, never dropped.
    """
    if not isinstance(item, dict):
        return etext(item)
    name, value, units = (etext(item.get(k)) for k in ("name", "value", "units"))
    lead = " ".join(x for x in (value, units) if x)
    first = f"**{name}:** {lead}".rstrip() if name else lead
    note = etext(item.get("note"))
    # etext is non-empty exactly when text is, so testing note keeps the old condition.
    extras: List[str] = [note] if note else []
    extras += [f"{esc(k)}: {etext(v)}" for k, v in sorted(item.items())
               if k not in ("name", "value", "units", "note") and text(v)]
    if extras:
        first = f"{first} ({'; '.join(extras)})".strip()
    return first or None


def _lookup_callout(r: Dict[str, Any], field: str, title: str) -> Optional[str]:
    # Rows carry no check flag; only the head counts them.
    items = [line for x in r.get(field) or [] if (line := _param_item(x))]
    if not items:
        return None
    suffix = " *(inferred)*" if r.get(f"{field}_conf") == "inferred" else ""
    lines = [f"- {s}" for s in items]
    evidence = etext(r.get(f"{field}_evidence"))
    if evidence:
        lines.extend(["", f"*Source: {evidence}*"])
    return callout("abstract", f"{title} ({len(items)}){suffix}", lines, collapsed=True)


def _methods(r: Dict[str, Any]) -> Optional[str]:
    hyg = r.get("hygiene") or {}
    fields = ("methods_summary", "experimental_conditions", "statistical_methods")
    one_liners = [f"{label}: {etext(hyg.get(k))}" for label, k in
                  (("Software", "software_code"), ("Data", "data_availability")) if text(hyg.get(k))]
    blocks = [etext(r.get(f)) for f in fields]
    blocks.append("\n".join(one_liners) or None)
    blocks.append(_lookup_callout(r, "materials_systems", "Materials and systems"))
    blocks.append(_lookup_callout(r, "key_parameters", "Key parameters"))
    return section(heading("Methods", *(r.get(f"{f}_conf") for f in fields)), blocks)


def _result_bullet(q: Dict[str, Any]) -> Optional[str]:
    claim, cond = (etext(q.get(k)) for k in ("claim", "conditions"))
    loc = text(q.get("evidence_location"))
    value_units = " ".join(x for x in (etext(q.get("value")), etext(q.get("units"))) if x)
    # The locator is a trailing code span, which reads as a tag rather than as prose.
    parts = [f"**{claim}:**" if claim else None, value_units or None,
             f"({cond})" if cond else None, code_span(loc) if loc else None]
    body = " ".join(p for p in parts if p)
    return f"- {body}" if body else None


def _results(r: Dict[str, Any]) -> Optional[str]:
    """Result bullets. Rows carry no check flag; the head's `Checks:` line counts them."""
    bullets_ = [b for q in r.get("quantitative_results") or [] if (b := _result_bullet(q))]
    return section("## Results", ["\n".join(bullets_)] if bullets_ else [])


def checks_line(checks: Optional[PaperOutcomes]) -> Optional[str]:
    """The `Checks:` line in the machine head once the paper has been checked."""
    if checks is None:
        return None
    outcomes = list(checks.values())
    flagged = sum(1 for o in outcomes if o in FLAGGED)
    return (f"Checks: {len(outcomes)} rows checked, {flagged} flagged, "
            f"{outcomes.count(NOT_VERIFIABLE)} not verifiable by code.")


def provenance_line(fill: Fill) -> str:
    """A filled expression's provenance: one italic line after the symbols."""
    line = f"Transcribed from the page image (PDF p. {fill.page}) by a later pass, {fill.written_at[:10]}."
    note = etext(fill.note)
    if fill.confidence == MEDIUM and note:
        line += f" Uncertain: {note}"
    elif fill.confidence == LOW and note:
        line += f" Low confidence, check against the PDF: {note}"
    return f"*{line}*"


def _equations(r: Dict[str, Any], citekey: str, fills: Optional[Dict[int, Fill]] = None) -> Optional[str]:
    eqs = r.get("key_equations") or []
    if not eqs:
        return None
    labels = assign_labels(eqs, citekey)
    rendered: List[str] = []
    if len(eqs) >= 2:
        # The equation index table: two or more equations, rows in record order to match the blocks.
        rows = ["| Eq. | Defines | Derived from |", "|---|---|---|"]
        for eq, lab in zip(eqs, labels):
            derived = [resolve_derived_from(d, labels, citekey, in_table=True)
                       for d in eq.get("derived_from") or [] if text(d)]
            rows.append(f"| {table_link(lab)} | {cell(eq.get('defines'))} | {', '.join(derived)} |")
        rendered.append("\n".join(rows))
    for position, (eq, lab) in enumerate(zip(eqs, labels), 1):
        blocks: List[Optional[str]] = [f"### {lab.display}"]
        # expression is a math destination and is never escaped; defines is prose.
        expr, defines = text(eq.get("expression")), etext(eq.get("defines"))
        # Filled expressions: only where the JSON's is null; an extracted expression always wins.
        fill = (fills or {}).get(position) if expr is None else None
        if fill is not None:
            # A transcription broken over lines is one display; LaTeX ignores the line breaks.
            expr = " ".join((fill.expression or "").split()) or None
            fill = fill if expr else None
        anchor = f"^{lab.block_id}"
        # The anchored block always self-identifies, because hover is the
        # primary affordance. Normal case: the math is the identifier. Null
        # expression: the anchored paragraph carries the display label.
        if expr:
            blocks.append(f"$${expr}$$\n{anchor}")
            if defines:
                blocks.append(f"**Defines:** {defines}")
        elif defines:
            logger.warning("null expression %s %s", citekey, lab.display)
            blocks.append(f"**{lab.display}.** Expression not extracted. Defines: {defines}\n{anchor}")
        else:
            logger.warning("null expression and defines %s %s", citekey, lab.display)
            blocks.append(f"**{lab.display}.** Expression and description not extracted.\n{anchor}")
        syms = []
        for s in eq.get("symbols") or []:
            sym, meaning = text(s.get("symbol")), etext(s.get("meaning"))   # symbol is math, meaning is prose
            if sym:
                syms.append(f"- ${sym}$: {meaning}" if meaning else f"- ${sym}$")
        # A fill's unlisted symbols stay in the store and do not render:
        # with a null expression nearly every symbol is unlisted, so bullets would repeat the math.
        blocks.append("\n".join(syms) or None)
        if fill is not None:
            blocks.append(provenance_line(fill))
        derived = [resolve_derived_from(d, labels, citekey) for d in eq.get("derived_from") or [] if text(d)]
        tail = []
        if derived:
            tail.append(f"Derived from {', '.join(derived)}.")
        if text(eq.get("derivation_note")):
            tail.append(f"Derivation: {etext(eq.get('derivation_note'))}")
        blocks.append("\n".join(tail) or None)
        if text(eq.get("evidence_location")):
            blocks.append(f"*{etext(eq.get('evidence_location'))}*")
        rendered.append("\n\n".join(b for b in blocks if b))
    return "## Key equations\n\n" + "\n\n".join(rendered)


def _source_issues(r: Dict[str, Any]) -> Optional[str]:
    issues = (r.get("quality") or {}).get("source_issues") or []
    out = []
    for issue in issues:
        lines = [f"**{label}:** {etext(issue.get(k))}" for label, k in
                 (("What", "what"), ("Where", "where"), ("Reason", "reason"), ("Ruled out", "ruled_out"))
                 if text(issue.get(k))]
        out.append(callout("warning", "Discrepancy noted during extraction", lines))
    return section("## Source issues", out)


def _concepts(r: Dict[str, Any], index: ConceptIndex, citekey: str) -> Optional[str]:
    # 0.6.0 buckets are label-plus-list paragraphs, separated by a blank line.
    if has_used_as(r):
        return section("## Concepts", ["\n\n".join(render_concepts(r, index, citekey, used_as=True))])
    return section("## Concepts", ["\n".join(render_concepts(r, index, citekey))])


def _title_block(r: Dict[str, Any], view: Optional[PaperView], held: Optional[str] = None) -> str:
    title = etext((r.get("bib") or {}).get("title"))
    lines = [f"# {title}" if title else None]
    if view is not None and not view.in_zotero:
        # Directly under the H1. The blank line after it ends the callout, which
        # would otherwise swallow the source line as a lazy continuation.
        lines.append(NOT_IN_ZOTERO + "\n")
    elif held is not None:
        # An item in Zotero held out on its PDF (eligibility.NO_PDF or PDF_CHANGED).
        lines.append(PDF_HELD_OUT + "\n")
    lines.append(source_line(r, view))
    return "\n".join(x for x in lines if x)


def render_head(r: Dict[str, Any], citekey: str, index: ConceptIndex, view: Optional[PaperView] = None,
                fills: Optional[Dict[int, Fill]] = None, held: Optional[str] = None,
                checks: Optional[PaperOutcomes] = None) -> str:
    """Build the full head block in its fixed section order; every section is omitted when null.

    `citekey` is the identifier used in log lines (the item key). `fills` are the stored
    transcriptions of this extraction's null equations, by 1-based position.
    `held` is why the paper is out of the corpus (eligibility.py), None when it is in. `checks` are its row check
    outcomes for this extraction, None when unchecked: the note is then byte for byte as before.
    """
    q = r.get("quality") or {}
    parts: List[Optional[str]] = [
        _title_block(r, view, held),
        section(heading("Summary", r.get("core_finding_conf")), [etext(r.get("core_finding"))]),
        _takeaways(r),
        section(heading("Background", r.get("background_motivation_conf")), [etext(r.get("background_motivation"))]),
        # novelty and novelty_conf are JSON-only.
        section(heading("Relation to prior work", r.get("comparison_to_prior_conf")),
                [etext(r.get("comparison_to_prior"))]),
        _concepts(r, index, citekey),
        _methods(r),
        _results(r),
        _equations(r, citekey, fills),
    ]
    for field, title_ in (("assumptions", "Assumptions"), ("limitations", "Limitations"),
                          ("open_questions", "Open questions")):
        parts.append(section(heading(title_, r.get(f"{field}_conf")), [bullets(r.get(field))]))
    parts.append(_source_issues(r))
    parts.append(section("## Extraction caveats", [bullets(q.get("flag_reasons")), etext(q.get("notes"))]))
    parts.append(checks_line(checks))
    return "\n\n".join(p for p in parts if p)
