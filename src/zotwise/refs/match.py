"""Key citation matching rules. Pure functions: no network, no files.

A Crossref record is accepted for a verbatim reference string only when the first-author
surname and the year agree, and (for a bibliographic search hit) volume plus first page
or the title agree as well. A missing link costs less than a wrong one.
"""

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..render.zotero_meta import normalize_for_compare, strip_html

PRINTED_DOI = "printed_doi"
BIBLIOGRAPHIC = "bibliographic"

# Bumped whenever the rules below change, so unmatched verdicts made under older rules are
# re-queried once. 1: first run. 2: article numbers, compound surnames.
# 3: leading tokens joined only across particles, preprints and update notices rejected;
# matches made under 2 or earlier are re-checked once (crossref.recheck_matches).
RULE_VERSION = 3
# Never accepted, whatever else agrees (posted-content is Crossref's type for a preprint).
REJECTED_TYPES = frozenset({"posted-content"})

# A DOI: the 10. prefix, a registrant code, a slash, then anything up to whitespace.
_DOI = re.compile(r"10\.\d{4,9}/\S+")
_YEAR = re.compile(r"(?<!\d)(1[89]\d\d|20\d\d)(?!\d)")
_LEAD_MARKER = re.compile(r"^\s*(?:\[\d+\]|\(\d+\)|\d+\.)\s*")
_TOKEN = re.compile(r"[^\s,;:()]+")
_NUMBER = re.compile(r"[A-Za-z]*\d+[A-Za-z]*")
_PAIRS = {")": "(", "]": "["}
_NAME_WORD = re.compile(r"[\s\-]+")
# Name particles: a string surname made only of these never matches one word of a compound name,
# so `da Costa` cannot ride on the `da` of `Ferro da Lumeno`.
_PARTICLES = frozenset({"da", "das", "de", "del", "della", "der", "den", "di", "do", "dos", "du",
                        "la", "le", "van", "von", "y", "e"})


@dataclass(frozen=True)
class CrossrefWork:
    """The fields of one Crossref record the strict check reads."""

    doi: Optional[str]
    title: Optional[str]
    family: Optional[str]          # first author's surname
    year: Optional[int]
    volume: Optional[str]
    first_page: Optional[str]
    score: Optional[float]
    article_number: Optional[str] = None   # stands in for the first page when Crossref has none
    kind: Optional[str] = None             # Crossref `type`
    update_to: bool = False                # an update notice (erratum, correction, retraction notice)


@dataclass(frozen=True)
class Verdict:
    accepted: bool
    reason: Optional[str]          # the first check that failed; None when accepted
    checks: Dict[str, Dict[str, Any]]


def extract_doi(text: str) -> Optional[str]:
    """The first printed DOI, lowercased, trailing punctuation and unbalanced brackets stripped."""
    match = _DOI.search(text)
    if not match:
        return None
    doi = match.group(0)
    while doi:
        last = doi[-1]
        if last in ".,;:'\"":
            doi = doi[:-1]
        elif last in _PAIRS and doi.count(last) > doi.count(_PAIRS[last]):
            doi = doi[:-1]
        else:
            break
    return doi.lower() or None


def _fold(text: str) -> str:
    """NFKC, casefold, diacritics removed, letters and digits only."""
    decomposed = unicodedata.normalize("NFKD", unicodedata.normalize("NFKC", text).casefold())
    return "".join(c for c in decomposed if c.isalnum() and not unicodedata.combining(c))


def _is_initial(token: str) -> bool:
    # "J.", "G.M.", "J.-P." or a bare "J": uppercase letters only once dots and hyphens go.
    letters = token.replace(".", "").replace("-", "")
    return bool(letters) and letters.isalpha() and letters.isupper() and (len(letters) == 1 or "." in token)


def _lead_tokens(text: str) -> List[str]:
    """Folded tokens from the first non-initial token on: where the first author's surname starts."""
    tokens = _TOKEN.findall(_LEAD_MARKER.sub("", text))
    while tokens and _is_initial(tokens[0]):
        tokens = tokens[1:]
    return [t for t in (_fold(t) for t in tokens[:4]) if t]


def _surname_prefixes(tokens: List[str]) -> List[str]:
    """The string's surname candidates: the first token, joined with the next only across name particles
    (`van der Brakel`), never with an initial or a second name, so `Li, N.` gives `li`, never `lin`."""
    out = [tokens[0]] if tokens else []
    for k in range(1, len(tokens)):
        if tokens[k - 1] not in _PARTICLES:
            break
        out.append("".join(tokens[:k + 1]))
    return out


def _family_runs(family: str) -> List[str]:
    """Each contiguous run of whole words of a compound family name, folded, particle-only runs left out:
    `Ferro da Lumeno` gives ferro, lumeno, ferroda, dalumeno and so on, never `da` alone."""
    words = [w for w in (_fold(x) for x in _NAME_WORD.split(family)) if w]
    runs = []
    for i in range(len(words)):
        for j in range(i + 1, len(words) + 1):
            if not all(w in _PARTICLES for w in words[i:j]):
                runs.append("".join(words[i:j]))
    return runs


def string_surname_ok(text: str, family: Optional[str]) -> bool:
    """The surname the string gives first equals Crossref's, as whole tokens (a particle such as
    `van der` may span several), so `Smithson` never matches `Smith`. It also agrees when it is a
    whole word of a compound family name (`Lumeno` in `Ferro da Lumeno`); `Li` and `Li, N.` never match `Lin`."""
    want = _fold(family or "")
    if not want:
        return False
    prefixes = _surname_prefixes(_lead_tokens(text))
    if want in prefixes:
        return True
    runs = set(_family_runs(family or ""))
    return any(p in runs for p in prefixes)


def string_years(text: str) -> List[int]:
    return [int(y) for y in _YEAR.findall(text)]


def _numbers(text: str) -> List[str]:
    return [n.casefold() for n in _NUMBER.findall(text)]


def _year(message: Dict[str, Any]) -> Optional[int]:
    # issued is Crossref's earliest of print and online; the others only fill a gap.
    for key in ("issued", "published-print", "published-online"):
        parts = (message.get(key) or {}).get("date-parts") or [[None]]
        if parts and parts[0] and isinstance(parts[0][0], int):
            return parts[0][0]
    return None


def work_from_message(message: Dict[str, Any]) -> CrossrefWork:
    """One Crossref `message` (or search `items` entry) to the fields the check reads."""
    authors = message.get("author") or []
    first = next((a for a in authors if a.get("sequence") == "first"), authors[0] if authors else {})
    titles = message.get("title") or []
    page = str(message.get("page") or "")
    first_page = re.split(r"[-‐-―−]", page)[0].strip() or None
    score = message.get("score")
    article = str(message.get("article-number") or "").strip() or None
    return CrossrefWork(
        doi=(message.get("DOI") or "").lower() or None,
        title=strip_html(titles[0]) if titles else None,
        family=first.get("family") or first.get("name"),
        year=_year(message),
        volume=str(message["volume"]) if message.get("volume") else None,
        first_page=first_page,
        score=float(score) if isinstance(score, (int, float)) else None,
        article_number=article,
        kind=str(message["type"]) if message.get("type") else None,
        update_to=bool(message.get("update-to")),
    )


def record_type_ok(work: CrossrefWork) -> bool:
    """The record type rule: not a preprint and not an update notice."""
    return work.kind not in REJECTED_TYPES and not work.update_to


def check(text: str, work: CrossrefWork, rule: str) -> Verdict:
    """The strict check. A printed DOI needs surname and year; a search hit also needs volume
    plus first page, or a title the string carries (normalized as for the Zotero mismatch check, as a substring).
    With no Crossref page, the article number is compared in its place."""
    years = string_years(text)
    numbers = _numbers(text)
    first = work.first_page or work.article_number
    norm_title = normalize_for_compare(work.title) if work.title else ""
    checks: Dict[str, Dict[str, Any]] = {
        "surname": {"string": " ".join(_lead_tokens(text)[:2]), "crossref": work.family,
                    "ok": string_surname_ok(text, work.family)},
        "year": {"string": years, "crossref": work.year,
                 "ok": work.year is not None and any(abs(y - work.year) <= 1 for y in years)},
        "volume_page": {"crossref": [work.volume, first],
                        "ok": bool(work.volume and first and work.volume.casefold() in numbers
                                   and first.casefold() in numbers)},
        "title": {"crossref": work.title,
                  "ok": bool(norm_title) and norm_title in normalize_for_compare(text)},
        "record_type": {"crossref": [work.kind, work.update_to], "ok": record_type_ok(work)},
    }
    if not checks["surname"]["ok"]:
        return Verdict(False, "surname", checks)
    if not checks["year"]["ok"]:
        return Verdict(False, "year", checks)
    if rule == BIBLIOGRAPHIC and not (checks["volume_page"]["ok"] or checks["title"]["ok"]):
        return Verdict(False, "volume_page_or_title", checks)
    if not checks["record_type"]["ok"]:
        return Verdict(False, "record_type", checks)
    return Verdict(True, None, checks)
