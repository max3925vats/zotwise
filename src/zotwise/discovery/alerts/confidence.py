"""How sure an alert match is: `high`, `medium`, `low` or `suspect`, from four signals.

- Method: an identifier (`doi_in_url`, `id_converted`, `page`) is stronger than the title search (`crossref`).
- Title agreement, 0 to 1: both titles case-folded and ASCII-folded, punctuation dropped, compared over the
  shorter one's length, so a title Scholar cut off (at about 120 characters, with or without an ellipsis) still
  agrees with the full one. An alert title wholly contained in the record's title agrees (1.0).
- First author: the record's first author's surname (any word of it, folded) is a word of the alert's first
  author, the first name on the line; a name further along the line is a co-author and confirms nothing. Scholar
  often writes a name given-name last ("M Łukasz"), so the record's first given name as a whole word counts too.
  Unknown when either side has no name; otherwise confirmed or not.
- Year: the record's year is within -1 to +3 of the alert line's year. Unknown passes.

Tiers:
- Identifier: high when the title agrees (0.80 or more) or the author is confirmed and the year fits; medium when
  the author is not contradicted (confirmed or unknown); low otherwise.
- Title search: high when the title agrees (0.90 or more), the author is confirmed and the year fits; medium when
  the title agrees (0.75 or more) and the author is not contradicted; low otherwise. A result from rank 4 to 10 is
  at most medium.
- Suspect, whatever the method: the title agrees below 0.75 and the author is not confirmed.

A suspect is never made a candidate: the listing ends `unmatched`, its note `doubtful match: <DOI>`, the DOI kept in
`resolved_from` so a reviewer can restore it (`rematch --override`). High, medium and low pass on as before.
"""

import re
import sqlite3
import unicodedata
from typing import Any, Mapping, Optional, Set, Union

from rapidfuzz import fuzz

from ..store import Candidate
from .match import CROSSREF, DOI_IN_URL, ID_CONVERTED, PAGE
from .parse import split_author_line

HIGH, MEDIUM, LOW, SUSPECT = "high", "medium", "low", "suspect"
TIERS = (HIGH, MEDIUM, LOW, SUSPECT)
IDENTIFIER = frozenset({DOI_IN_URL, ID_CONVERTED, PAGE})
CONFIRMED, CONTRADICTED, UNKNOWN = "confirmed", "contradicted", "unknown"
YEAR_BEFORE, YEAR_AFTER = 1, 3            # the record's year may be this much before or after the alert's
ID_TITLE, SEARCH_TITLE, AGREE_TITLE = 0.80, 0.90, 0.75
MAX_HIGH_RANK = 3                        # a title search result ranked below this is at most medium
DOUBTFUL = "doubtful match"
Listing = Union[Mapping[str, Any], sqlite3.Row]     # gives `raw_title` and `raw_authors_venue`
# Letters NFKD does not split into a base letter and a mark.
_LETTERS = str.maketrans({"ł": "l", "Ł": "l", "ø": "o", "Ø": "o", "đ": "d", "Đ": "d", "ß": "ss", "æ": "ae",
                          "Æ": "ae", "œ": "oe", "Œ": "oe", "ı": "i", "þ": "th"})
_RANK = re.compile(r"title rank (\d+)")
_ELLIPSIS = ("…", "...")


def fold(text: Optional[str]) -> str:
    """Case-folded, ASCII-folded, punctuation and symbols as spaces, single-spaced."""
    decomposed = unicodedata.normalize("NFKD", (text or "").translate(_LETTERS))
    plain = "".join(c for c in decomposed if not unicodedata.combining(c)).casefold()
    plain = plain.encode("ascii", "ignore").decode("ascii")
    return " ".join(re.sub(r"[^0-9a-z]+", " ", plain).split())


def title_agreement(alert_title: Optional[str], record_title: Optional[str]) -> float:
    """0 to 1 (module notes); 0.0 when either title is empty."""
    raw = (alert_title or "").rstrip()
    for mark in _ELLIPSIS:
        if raw.endswith(mark):
            raw = raw[:-len(mark)]
    a, b = fold(raw), fold(record_title)
    if not a or not b:
        return 0.0
    if a in b:
        return 1.0
    n = min(len(a), len(b))
    return float(fuzz.ratio(a[:n], b[:n])) / 100.0


def _words(text: Optional[str]) -> Set[str]:
    return set(fold(text).split())


def first_author(author_line: Optional[str], cand: Candidate) -> str:
    """CONFIRMED, CONTRADICTED or UNKNOWN (module notes)."""
    authors = split_author_line(author_line or "").authors
    line = _words(authors[0]) if authors else set()
    first = cand.authors[0] if cand.authors else {}
    surname = _words(first.get("family"))
    if not line or not surname:
        return UNKNOWN
    names = {w for w in surname | _words(first.get("given")) if len(w) > 1}
    return CONFIRMED if names & line else CONTRADICTED


def year_fits(author_line: Optional[str], cand: Candidate) -> bool:
    alert_year = split_author_line(author_line or "").year
    if alert_year is None or cand.year is None:
        return True
    return alert_year - YEAR_BEFORE <= cand.year <= alert_year + YEAR_AFTER


def rank_of(note: Optional[str]) -> Optional[int]:
    """The title search rank a stored note gives (`title rank N`), for listings matched before ranks were kept."""
    m = _RANK.search(note or "")
    return int(m.group(1)) if m else None


def confidence(listing: Listing, record: Candidate, match: str, rank: Optional[int]) -> str:
    """The tier of one match. `listing` gives `raw_title` and `raw_authors_venue` (an alert_listings row)."""
    line = listing["raw_authors_venue"]
    title = title_agreement(listing["raw_title"], record.title)
    author = first_author(line, record)
    year_ok = year_fits(line, record)
    if title < AGREE_TITLE and author != CONFIRMED:
        return SUSPECT
    if match in IDENTIFIER:
        if title >= ID_TITLE or (author == CONFIRMED and year_ok):
            return HIGH
        return MEDIUM if author != CONTRADICTED else LOW
    if match == CROSSREF:
        if title >= SEARCH_TITLE and author == CONFIRMED and year_ok and (rank is None or rank <= MAX_HIGH_RANK):
            return HIGH
        if title >= AGREE_TITLE and author != CONTRADICTED:
            return MEDIUM
        return LOW
    return LOW


def tiers_text(tiers: Mapping[str, int]) -> str:
    """`confidence high N, medium N, low N, suspect N`, for a run's lines."""
    return "confidence " + ", ".join(f"{t} {int(tiers.get(t, 0))}" for t in TIERS)


__all__ = ["CONFIRMED", "CONTRADICTED", "DOUBTFUL", "HIGH", "Listing", "LOW", "MEDIUM", "SUSPECT", "TIERS", "UNKNOWN",
           "confidence", "first_author", "fold", "rank_of", "tiers_text", "title_agreement",
           "year_fits"]
