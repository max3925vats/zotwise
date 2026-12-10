"""The Crossref title rule for alert listings, and the listing record's JSON form.

The resolver (resolve.py) runs a listing's link first; the title search is its last step before `unmatched`,
and `decision` is the rule it applies to each Crossref result: both titles are compared as plain text
(`title_text`, escaped tags too) by their token set ratio (RapidFuzz, on normalised titles), which must reach
`alert_title_min_ratio` (0.92); the shorter title's token count over the longer's must reach
`alert_title_min_coverage` (0.75), since a token set ratio is 1.0 whenever one title's words are a subset of
the other's, and an alert title ending in an ellipsis is measured against the Crossref title cut to its word
count. The first author surname or the year (within 1) must agree, and both when the shorter title is under 5
tokens. A fragment (the shorter title's words a contiguous run of the longer's, at least 3 words, surname
agreeing, year agreeing or absent from the alert) undoes a coverage or short-title rejection. A peer-review item
is never accepted, nor a result when exactly one of the two titles starts as a notice (a correction, erratum,
retraction ...).
"""

import dataclasses
import json
import logging
import unicodedata
from dataclasses import dataclass
from typing import Any, List, Optional, Tuple

from rapidfuzz import fuzz

from ...refs.match import _fold, string_surname_ok
from ...render.zotero_meta import normalize_for_compare, strip_html
from ..records import title_text
from ..store import Candidate
from .checks import REVIEW_SUFFIX

logger = logging.getLogger(__name__)

DOI_IN_URL, CROSSREF, UNMATCHED = "doi_in_url", "crossref", "unmatched"
# The resolver's other kinds: a link never made a candidate, an identifier converted, an article page read.
IGNORED, ID_CONVERTED, PAGE = "ignored", "id_converted", "page"
# The kinds that carry a record (a candidate with a DOI).
MATCHED_KINDS = (DOI_IN_URL, ID_CONVERTED, PAGE, CROSSREF)
MIN_RATIO = 0.92


def _words(text: str) -> List[str]:
    """Title words in order: plain text first (`title_text`: entities decoded, escaped tags and MathML markup
    gone), any tag left stripped, NFKC, casefold, punctuation and symbols to spaces."""
    folded = unicodedata.normalize("NFKC", strip_html(title_text(text) or "")).casefold()
    return "".join(" " if unicodedata.category(c)[0] in "PSZ" else c for c in folded).split()


def _tokens(text: str) -> set:
    """The set of `_words`: what the token set ratio and coverage count."""
    return set(_words(text))


def token_set_ratio(a: str, b: str) -> float:
    """RapidFuzz's token set ratio on the normalised titles, from 0 to 1. 1.0 for the same words in any order,
    and also when one title's words are a subset of the other's (hence the coverage guard)."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    # The tokens are already normalised, so RapidFuzz's own processor is not applied on top.
    return float(fuzz.token_set_ratio(" ".join(sorted(ta)), " ".join(sorted(tb)), processor=None)) / 100.0


_ELLIPSES = ("\u2026", "...")


def _untruncated(alert: str) -> Optional[str]:
    """The alert title without its trailing ellipsis, when Google Scholar cut it off; None when it was not cut."""
    text = (alert or "").rstrip()
    for mark in _ELLIPSES:
        if text.endswith(mark):
            return text[:-len(mark)].rstrip()
    return None


def coverage(alert: str, crossref: str, truncation: bool = True) -> Tuple[float, int]:
    """(shorter title's token count over the longer's, the shorter's token count); (0.0, 0) when one is empty.
    The alert title comes first. With `truncation`, an alert title ending in an ellipsis loses it and the
    Crossref title is cut to the alert title's whitespace word count first, so a title Google Scholar cut off
    is measured against the same stretch of the full one."""
    a, b = alert, crossref
    cut = _untruncated(alert) if truncation else None
    if cut is not None:
        a = cut
        words = len((title_text(cut) or "").split())
        b = " ".join((title_text(crossref) or "").split()[:words])
    na, nb = len(_tokens(a)), len(_tokens(b))
    if not na or not nb:
        return 0.0, 0
    return min(na, nb) / max(na, nb), min(na, nb)


SHORT_TITLE_TOKENS = 5      # a shorter title below this needs both surname and year (guard on)
MIN_COVERAGE = 0.75
_PEER_REVIEW_DOI = REVIEW_SUFFIX
_PEER_REVIEW_TITLES = ("review for ", "author response for ", "decision letter for ")


def is_peer_review(cand: Candidate) -> bool:
    """A Crossref peer-review record (a review, an author response or a decision letter on a paper): its title
    holds the whole paper title, so no coverage value tells it from the paper."""
    if cand.work_type == "peer-review":
        return True
    if cand.doi and _PEER_REVIEW_DOI.search(cand.doi):
        return True
    return (title_text(cand.title) or "").casefold().startswith(_PEER_REVIEW_TITLES)


FRAGMENT_MIN_WORDS = 3      # a fragment shorter than this is never a match on its own
# Notice prefixes, as word sequences: matched at the start, whole words only, so
# "Correctional facility" is not a notice. "Correction to" and "Retraction Note" are covered by their first word.
_NOTICES = tuple(tuple(n.split()) for n in (
    "correction", "corrigendum", "erratum", "editorial note", "retraction", "retracted",
    "expression of concern", "withdrawn", "notice of retraction"))


def is_notice(title: Optional[str]) -> bool:
    """A correction, erratum, retraction or editorial note record: its title names the paper it is about, so
    coverage alone cannot tell it from the paper."""
    words = _words(title or "")
    return any(tuple(words[:len(n)]) == n for n in _NOTICES)


def is_fragment(alert: str, crossref: Optional[str]) -> bool:
    """The shorter title, ellipsis removed, is a contiguous run of at least FRAGMENT_MIN_WORDS of
    the longer title's words, in order. Book chapters and series papers are often listed under a cut-off piece
    of their title with no ellipsis, which coverage cannot tell from a different short title."""
    a, b = _words(_untruncated(alert) or alert), _words(crossref or "")
    short, long_ = (a, b) if len(a) <= len(b) else (b, a)
    n = len(short)
    if n < FRAGMENT_MIN_WORDS:
        return False
    return any(long_[i:i + n] == short for i in range(len(long_) - n + 1))


@dataclass(frozen=True)
class TitleRule:
    """The Crossref title match's cut-offs: token set ratio and coverage. Config may override either."""

    min_ratio: float = MIN_RATIO
    min_coverage: float = MIN_COVERAGE

    @classmethod
    def from_config(cls, cfg: Any) -> "TitleRule":
        """`alert_title_min_ratio` and `alert_title_min_coverage` when set, else the defaults."""
        ratio, share = cfg.alert_title_min_ratio, cfg.alert_title_min_coverage
        return cls(MIN_RATIO if ratio is None else ratio, MIN_COVERAGE if share is None else share)


def candidate_json(cand: Candidate) -> str:
    return json.dumps(dataclasses.asdict(cand))


def candidate_from_json(text: str) -> Candidate:
    d = json.loads(text)
    d["issns"] = tuple(d.get("issns") or ())
    d["authors"] = tuple(d.get("authors") or ())
    if d.get("referenced_works") is not None:
        d["referenced_works"] = tuple(d["referenced_works"])
    return Candidate(**d)


def agreements(surname: Optional[str], year: Optional[int], cand: Candidate) -> Tuple[bool, bool]:
    """(first author surname agrees, year within 1 agrees)."""
    family = (cand.authors[0].get("family") if cand.authors else None) or None
    surname_ok = bool(surname and family and string_surname_ok(surname, family))
    year_ok = year is not None and cand.year is not None and abs(year - cand.year) <= 1
    return surname_ok, year_ok


PEER_REVIEW, COVERAGE, SHORT_TITLE, AGREEMENT, RATIO = "peer_review", "coverage", "short_title", "agreement", "ratio"
NOTICE, FRAGMENT = "notice", "fragment"


def decision(title: str, surname: Optional[str], year: Optional[int], cand: Candidate,
             rule: TitleRule = TitleRule()) -> Tuple[Optional[str], bool, float]:
    """The title match on one Crossref result: (reason, accepted, token set ratio). The reason is why it is
    rejected, or FRAGMENT when the fragment check accepted what coverage rejects, or None when accepted
    plainly. The alert title comes first."""
    reason, ratio = _base_reason(title, surname, year, cand, rule)
    if reason is None:
        # A notice matched to its paper (or the reverse) names the paper in full, so it passes the ratio.
        return (NOTICE, False, ratio) if is_notice(title) != is_notice(cand.title) else (None, True, ratio)
    if reason in (COVERAGE, SHORT_TITLE) and is_fragment(title, cand.title):
        surname_ok, year_ok = agreements(surname, year, cand)
        if surname_ok and (year_ok or year is None) and is_notice(title) == is_notice(cand.title):
            return FRAGMENT, True, ratio
    return reason, False, ratio


def reject_reason(title: str, surname: Optional[str], year: Optional[int], cand: Candidate,
                  rule: TitleRule = TitleRule()) -> Tuple[Optional[str], float]:
    """The title match on one Crossref result: (why it is rejected, or None when accepted; token set ratio).
    The alert title comes first."""
    reason, accepted, ratio = decision(title, surname, year, cand, rule)
    return (None if accepted else reason), ratio


def _base_reason(title: str, surname: Optional[str], year: Optional[int], cand: Candidate,
                 rule: TitleRule) -> Tuple[Optional[str], float]:
    """Peer review, ratio, coverage, short title and agreement; `decision` adds the notice and fragment checks."""
    ratio = token_set_ratio(title, cand.title)
    if is_peer_review(cand):
        return PEER_REVIEW, ratio
    surname_ok, year_ok = agreements(surname, year, cand)
    if ratio < rule.min_ratio:
        return RATIO, ratio
    if rule.min_coverage > 0:
        share, shorter = coverage(title, cand.title)
        if share < rule.min_coverage:
            return COVERAGE, ratio
        if shorter < SHORT_TITLE_TOKENS:
            return (None if surname_ok and year_ok else SHORT_TITLE), ratio
    return (None if surname_ok or year_ok else AGREEMENT), ratio


def crossref_accepts(title: str, surname: Optional[str], year: Optional[int], cand: Candidate,
                     rule: TitleRule = TitleRule()) -> Tuple[bool, float]:
    """The title match on one Crossref result: (accepted, token set ratio)."""
    reason, ratio = reject_reason(title, surname, year, cand, rule)
    return reason is None, ratio


def _title_id(title: str, surname: Optional[str]) -> str:
    return f"{normalize_for_compare(title)}|{_fold(surname or '')}"
