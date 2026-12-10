"""The right-paper check, before extraction and again over extracted papers.

`doi_found` when the Zotero DOI is in the normalised text of PDF pages 1 and 2 with spaces removed; else
`title_found` when the title score reaches `check_title_threshold`; else `title_not_found`, which holds the
paper (`wrong_pdf`). A title under four words passes as `title_too_short`, and one missing as `no_title`. Pages 1 and 2 both unreadable to code give `unreadable`, which passes: the model reads
the page images, and the metadata mismatch after extraction is the backstop.
"""

import re
from dataclasses import dataclass
from typing import Any, Dict, Optional

from ..zotero.inventory import normalize_doi
from .match import title_score
from .pages import PdfText, normalise

DOI_FOUND, TITLE_FOUND, TITLE_NOT_FOUND, UNREADABLE = "doi_found", "title_found", "title_not_found", "unreadable"
# An item with no Zotero title and no DOI on the pages: nothing to compare, so it passes (never a hold).
NO_TITLE = "no_title"
# A title under MIN_TITLE_WORDS words and no DOI on the pages: short titles ("Layout", "Error bars") match ordinary
# text on other papers' pages (the first calibration), so it passes and is listed, never a hold.
TITLE_TOO_SHORT = "title_too_short"
MIN_TITLE_WORDS = 4
OUTCOMES = (DOI_FOUND, TITLE_FOUND, TITLE_NOT_FOUND, UNREADABLE, NO_TITLE, TITLE_TOO_SHORT)
FIRST_PAGES = (1, 2)
_SPACES = re.compile(r"\s+")


@dataclass(frozen=True)
class Thresholds:
    """The calibrated values the check needs (config.toml)."""

    title: float
    min_chars: int
    max_bad_share: float


@dataclass(frozen=True)
class AttachmentResult:
    outcome: str
    score: Optional[float]           # the title score; None when the DOI decided it or the pages are unreadable

    @property
    def holds(self) -> bool:
        return self.outcome == TITLE_NOT_FOUND


def first_pages_text(pdf: PdfText) -> str:
    return pdf.joined(FIRST_PAGES)


def doi_on_pages(doi: Optional[str], text: str) -> bool:
    """The DOI, lowercased with no resolver prefix, in the page text with spaces removed (a DOI broken over a
    line still matches)."""
    norm = normalize_doi(doi)
    return norm is not None and norm in _SPACES.sub("", text)


def title_words(title: Optional[str]) -> int:
    """Words of the normalised title."""
    return len(normalise(title or "").split())


def check_attachment(item: Dict[str, Any], pdf: PdfText, t: Thresholds) -> AttachmentResult:
    """The right-paper check for one item and the PDF ingest would read."""
    text = first_pages_text(pdf)
    if doi_on_pages(item.get("doi"), text):
        return AttachmentResult(DOI_FOUND, None)
    first = [p for n in FIRST_PAGES if (p := pdf.page(n)) is not None]
    if not first or all(p.unreadable(t.min_chars, t.max_bad_share) for p in first):
        return AttachmentResult(UNREADABLE, None)
    if not normalise(item.get("title") or ""):
        return AttachmentResult(NO_TITLE, None)
    score = title_score(item.get("title") or "", text).score
    if title_words(item.get("title")) < MIN_TITLE_WORDS:
        return AttachmentResult(TITLE_TOO_SHORT, score)
    return AttachmentResult(TITLE_FOUND if score >= t.title else TITLE_NOT_FOUND, score)


def thresholds(cfg: Any) -> Optional[Thresholds]:
    """From config, or None while any of them is unset (the step is then skipped)."""
    if not cfg.gate_configured:
        return None
    return Thresholds(title=cfg.check_title_threshold, min_chars=cfg.check_unreadable_min_chars,
                      max_bad_share=cfg.check_unreadable_max_bad_share)
