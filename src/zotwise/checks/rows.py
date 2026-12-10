"""One paper's row checks: its result and parameter rows against the PDF it was read from.

Positions are 1-based over the field's object items, as the corpus tables number them (db/rows.py), so a row
check joins to its `results` or `parameters` row by (item key, position).

A record extracted from Markdown (`source.input` is `md` or `mixed`) cites text by section, not by
page. Its result row whose location cites no PDF page is searched over the whole PDF (`whole_pdf`).
A record without `source.input` was read from the PDF and is checked as before.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from .attachments import AttachmentResult, Thresholds as GateThresholds, check_attachment
from .numbers import check_parameter_value, check_table_value
from .pages import PdfText
from .quotes import cited_pages, pages_text, quote_outcome, score_quote

RESULTS, PARAMETERS = "results", "parameters"
# The corpus table each JSON field is loaded into.
FIELDS = {RESULTS: "quantitative_results", PARAMETERS: "key_parameters"}


@dataclass(frozen=True)
class Thresholds:
    """The calibrated values (config.toml)."""

    quote: float
    title: float
    min_chars: int
    max_bad_share: float
    suspect_rows: int
    suspect_share: float

    @property
    def gate(self) -> GateThresholds:
        return GateThresholds(title=self.title, min_chars=self.min_chars, max_bad_share=self.max_bad_share)


def thresholds(cfg: Any) -> Optional[Thresholds]:
    """From config, or None while any is unset (`zotwise check` then refuses)."""
    if not cfg.checks_configured:
        return None
    return Thresholds(quote=cfg.check_quote_threshold, title=cfg.check_title_threshold,
                      min_chars=cfg.check_unreadable_min_chars, max_bad_share=cfg.check_unreadable_max_bad_share,
                      suspect_rows=cfg.check_suspect_rows, suspect_share=cfg.check_suspect_share)


@dataclass(frozen=True)
class RowCheck:
    field: str
    position: int
    outcome: str
    score: Optional[float]
    pages: str


@dataclass
class PaperResult:
    rows: List[RowCheck] = field(default_factory=list)
    attachment: Optional[AttachmentResult] = None


def dict_items(record: Dict[str, Any], name: str) -> List[Dict[str, Any]]:
    """The field's object items, in order (as db/rows.py's _dicts)."""
    value = record.get(name)
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


def _text(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value.strip() else None


def whole_pdf(location: Optional[str], pages: int) -> Tuple[Optional[str], bool]:
    """The location as cited, or with every PDF page added when it cites none (searched over the whole PDF)."""
    if cited_pages(location) or not pages:
        return location, False
    every = "; ".join(f"PDF p. {i}" for i in range(1, pages + 1))
    return (f"{location}; {every}" if location else every), True


def from_markdown(record: Dict[str, Any]) -> bool:
    """Whether the record was extracted from Markdown (`source.input` `md` or `mixed`)."""
    source = record.get("source")
    return isinstance(source, dict) and source.get("input") in ("md", "mixed")


def check_result_row(row: Dict[str, Any], pdf: PdfText, t: Thresholds) -> Optional[Tuple[str, Optional[float], str]]:
    """(outcome, score, pages searched) for one quantitative_results row, or None when no check applies."""
    quote, location = _text(row.get("evidence_quote")), _text(row.get("evidence_location"))
    if quote is not None:
        qs = score_quote(quote, location, pdf, t.min_chars, t.max_bad_share, t.quote)
        return quote_outcome(qs, t.quote), qs.score, pages_text(qs.pages)
    value = row.get("value")
    nc = check_table_value(value if isinstance(value, str) else str(value) if value is not None else None,
                           location, pdf, t.min_chars, t.max_bad_share)
    return None if nc is None else (nc.outcome, None, pages_text(nc.pages))


def check_paper(item: Dict[str, Any], record: Dict[str, Any], pdf: PdfText, t: Thresholds) -> PaperResult:
    """Every after-extraction check that is about this paper alone (duplicates need the whole library)."""
    result = PaperResult(attachment=check_attachment(item, pdf, t.gate))
    markdown = from_markdown(record)
    for pos, row in enumerate(dict_items(record, FIELDS[RESULTS]), 1):
        if markdown:
            location = row.get("evidence_location")
            row = {**row, "evidence_location": whole_pdf(location if isinstance(location, str) else None,
                                                         len(pdf.pages))[0]}
        checked = check_result_row(row, pdf, t)
        if checked is not None:
            result.rows.append(RowCheck(RESULTS, pos, *checked))
    for pos, row in enumerate(dict_items(record, FIELDS[PARAMETERS]), 1):
        value = row.get("value")
        nc = check_parameter_value(value if isinstance(value, str) else str(value) if value is not None else None,
                                   pdf, t.min_chars, t.max_bad_share)
        result.rows.append(RowCheck(PARAMETERS, pos, nc.outcome, None, ""))
    return result
