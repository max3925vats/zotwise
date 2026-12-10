"""Fuzzy matching of quotes and titles on page text, on RapidFuzz.

Scores are `rapidfuzz.fuzz.partial_ratio_alignment` on normalised text, 0 to 100, with the aligned span of
the page. Numbers are compared exactly: a fuzzy score stays high when one digit changes, so the numbers of a
quote must each appear inside the aligned span.

Text layers break numbers: `1 1` for 11, `7 .7` for 7.7, `10 12` for 10^12,
`.225` for 0.225. Every text is read two ways, as written and with the whitespace inside numbers removed, and a
decimal point with no digit before it reads as `0.` in both. A page offers the numbers of both readings; a quote or
value passes when all the numbers of either of its readings are offered. The as-written reading is kept beside the
joined one so a table row such as `10 12 14` still offers 12 on its own.

The joining runs until the text stops changing, so `0 . 8` reads `0.8`; a middle or raised dot
between digits (`0·01`) is a decimal point, and a caret between digits (`10^18`) is dropped, so it reads as the
`1018` that NFKC makes of a superscript exponent. Both apply to quotes, values and page text alike.

Pre-2005 Elsevier symbol fonts come out of pypdf as other characters: `=` as `5`, the minus sign as
`2`, `+` as `1`, `±` as `6`, `≤` as `#`, `~` as `|`, `Δ` as `D` (`N 5165 g/l` for `N_A=165 g/l`). Mapping the page
back would break its real digits, so the quote is mapped instead (`old_symbol_reading`), for the comparison only.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import AbstractSet, FrozenSet, List, Optional

from rapidfuzz import fuzz

from .pages import normalise

# Digit strings, decimal points kept: "12.5" is one number, "1,000" two (alike on both sides, so it matches).
_NUMBER = re.compile(r"\d+(?:\.\d+)*")
# A point not after a letter, digit or point, before a digit: `.225`, `(.5`, `-.5`; not `eq.5` or `1..5`.
_LEADING_POINT = re.compile(r"(?<![\w.])\.(?=\d)")
# Whitespace after a digit and before a digit or a point and digit (`1 1`, `7 .7`), after a digit and before a point
# that a digit follows after more whitespace (the first gap of `0 . 8`), or after a digit and point and before a
# digit (`7. 7`). A point after a letter (`eq. 5`) never joins.
_GAP = re.compile(r"(?<=\d)\s+(?=\.?\d)|(?<=\d)\s+(?=\.\s+\d)|(?<=\d\.)\s+(?=\d)")
# A middle dot, dot operator or bullet operator between digits: a decimal point set as a raised dot.
_RAISED_POINT = re.compile(r"(?<=\d)[\u00b7\u22c5\u2219](?=\d)")
# A caret between digits: an exponent written out (`10^18`), read like the superscript NFKC flattens.
_CARET = re.compile(r"(?<=\d)\^(?=\d)")


# The old Elsevier symbol-font readings, quote side. `\u2212` is the minus sign; NFKC has already made a superscript
# minus one. A hyphen-minus counts only before a digit, where it is a minus, not a hyphen.
OLD_SYMBOLS = {"=": "5", "\u2212": "2", "+": "1", "\u00b1": "6", "\u2264": "#",
               "~": "|", "\u223c": "|", "\u2248": "|", "\u0394": "D"}
_OLD_SYMBOL = re.compile("[" + re.escape("".join(OLD_SYMBOLS)) + "]|-(?=\\d)")


def old_symbol_reading(quote: str) -> Optional[str]:
    """The quote as an old Elsevier symbol font reads in pypdf, or None when it has none of those symbols."""
    text = unicodedata.normalize("NFKC", quote or "")
    mapped = _OLD_SYMBOL.sub(lambda m: OLD_SYMBOLS.get(m.group(0), "2"), text)
    return mapped if mapped != text else None


@dataclass(frozen=True)
class Match:
    """A score and the aligned span of the searched text, widened to whole words."""

    score: float
    start: int
    end: int
    span: str


def _widen(text: str, start: int, end: int) -> tuple:
    """Widen [start, end) to the word boundaries around it, so a number cut at the span's edge stays whole."""
    while start > 0 and not text[start - 1].isspace():
        start -= 1
    while end < len(text) and not text[end].isspace():
        end += 1
    return start, end


def align(needle: str, haystack: str) -> Match:
    """Best alignment of normalised `needle` in normalised `haystack`; score 0 and an empty span when either
    is empty; `fuzz.ratio` over the whole haystack when the haystack is the shorter."""
    if not needle or not haystack:
        return Match(0.0, 0, 0, "")
    if len(haystack) < len(needle):
        # partial_ratio aligns the shorter string inside the longer, so a near-empty page would score 100 against
        # any quote: a plain ratio of the two instead, the whole page as the span.
        return Match(round(fuzz.ratio(needle, haystack), 2), 0, len(haystack), haystack)
    result = fuzz.partial_ratio_alignment(needle, haystack)
    if result is None:     # only with a score_cutoff, which is never passed; kept for the type checker
        return Match(0.0, 0, 0, "")
    start, end = _widen(haystack, result.dest_start, result.dest_end)
    return Match(round(result.score, 2), start, end, haystack[start:end])


def quote_score(quote: str, page_text: str) -> Match:
    """The quote, normalised here, against page text already normalised (pages.Page.text)."""
    return align(normalise(quote), page_text)


def title_score(title: str, first_pages_text: str) -> Match:
    """The Zotero title, normalised here, against the normalised text of PDF pages 1 and 2."""
    return align(normalise(title), first_pages_text)


def _number_text(text: str) -> str:
    """Normalised text with raised decimal points made points and carets between digits removed."""
    return _CARET.sub("", _RAISED_POINT.sub(".", normalise(text)))


def _join_gaps(text: str) -> str:
    """Remove the whitespace inside numbers until nothing changes: one pass turns `0 . 8` into `0. 8`."""
    while True:
        joined = _GAP.sub("", text)
        if joined == text:
            return joined
        text = joined


def numbers(text: str) -> List[str]:
    """Digit strings of the normalised text as written, decimal points kept, a leading point read as `0.`, in
    order (NFKC turns superscripts and full-width digits into ASCII digits first)."""
    return _NUMBER.findall(_LEADING_POINT.sub("0.", _number_text(text)))


def joined_numbers(text: str) -> List[str]:
    """The same with the whitespace between digits and decimal points removed first: `1 1` reads 11."""
    return _NUMBER.findall(_LEADING_POINT.sub("0.", _join_gaps(_number_text(text))))


def number_set(text: str) -> FrozenSet[str]:
    """Every number the text offers, in either reading."""
    return frozenset(numbers(text)) | frozenset(joined_numbers(text))


def found_in(text: str, have: AbstractSet[str]) -> bool:
    """All numbers of `text` in `have`, in one reading or the other."""
    return set(numbers(text)) <= have or set(joined_numbers(text)) <= have


def numbers_in(text: str, span: str) -> bool:
    """Every number of `text` (a quote or a value) appears as a whole number in `span`."""
    return found_in(text, number_set(span))
