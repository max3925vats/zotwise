"""Number checks for rows without a quote.

A `quantitative_results` row with no quote whose location cites a table: the numbers of its `value` must be in
the text of the cited page. One citing a figure or scheme, or on an unreadable page, is `not_verifiable` (code
cannot read a plot). A `key_parameters` row: the numbers of its `value` anywhere in the PDF text. A value
with no digits has nothing to check and is `not_verifiable`.
"""

import re
from dataclasses import dataclass
from typing import Optional, Tuple

from .match import found_in, numbers, numbers_in
from .pages import PdfText
from .quotes import FOUND, NO_PAGE, NOT_FOUND, NOT_VERIFIABLE, PAGE_OUT_OF_RANGE, cited_pages

_TABLE = re.compile(r"\btables?\b", re.IGNORECASE)
_FIGURE = re.compile(r"\b(fig\.?|figs\.?|figures?|schemes?)(?=\W|\d|$)", re.IGNORECASE)


@dataclass(frozen=True)
class NumberCheck:
    outcome: str
    pages: Tuple[int, ...]


def cites_table(location: Optional[str]) -> bool:
    return bool(_TABLE.search(location or ""))


def cites_figure(location: Optional[str]) -> bool:
    return bool(_FIGURE.search(location or ""))


def check_table_value(value: Optional[str], location: Optional[str], pdf: PdfText,
                      min_chars: Optional[int], max_bad_share: Optional[float]) -> Optional[NumberCheck]:
    """A result row with no quote. None when its location names neither a table nor a figure or scheme (no
    check applies). A table takes precedence over a figure named beside it."""
    if not cites_table(location):
        return NumberCheck(NOT_VERIFIABLE, ()) if cites_figure(location) else None
    named = cited_pages(location)
    pages = tuple(p for p in named if 1 <= p <= len(pdf.pages))
    if not pages:
        return NumberCheck(PAGE_OUT_OF_RANGE if named else NO_PAGE, ())
    needed = numbers(value or "")
    if not needed or all(pdf.pages[p - 1].unreadable(min_chars, max_bad_share) for p in pages):
        return NumberCheck(NOT_VERIFIABLE, pages)
    return NumberCheck(FOUND if numbers_in(value or "", pdf.joined(pages)) else NOT_FOUND, pages)


def check_parameter_value(value: Optional[str], pdf: PdfText, min_chars: Optional[int],
                          max_bad_share: Optional[float]) -> NumberCheck:
    """A key_parameters row: its value's numbers anywhere in the PDF text."""
    needed = numbers(value or "")
    if not needed or not pdf.pages or all(p.unreadable(min_chars, max_bad_share) for p in pdf.pages):
        return NumberCheck(NOT_VERIFIABLE, ())
    return NumberCheck(FOUND if found_in(value or "", pdf.all_numbers) else NOT_FOUND, ())
