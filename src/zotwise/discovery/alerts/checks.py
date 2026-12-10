"""A record found for a listing is checked before it is kept, and followed to the paper it belongs to.

- A peer review (a review, author response or decision letter) is followed by Crossref's `is-review-of` to the
  paper; failing that, its DOI with the review suffix taken off, when that is registered.
- A correction, erratum, editorial note or expression of concern is followed to the paper it updates
  (Crossref `update-to`).
- A component (a figure, table or supplementary file with its own DOI) gives its parent article: Crossref's
  `is-part-of`, else the DOI with the component suffix taken off, when that is registered.
- A dataset (a DataCite or Crossref dataset, a PDB entry) is rejected: the resolver goes on to its next step.
- A retracted or withdrawn paper, or a retraction or withdrawal notice, makes the listing ignored.

An alert is about a paper, so a notice listed as itself ("Correction to ...") is followed to its paper too.
Crossref's own record is read for every DOI kept (OpenAlex's retraction mark misses some): its `updated-by` notices
are the retraction and withdrawal check, and its relations and `update-to` drive the following.
"""

import re
from dataclasses import dataclass
from typing import Any, Iterable, List, Optional, Tuple

from ..notpaper import NOTICE_TYPES, RETRACTION_TYPES, WITHDRAWAL_TYPES
from ..store import normalize_doi
from .registry import Record, Registry

KEEP, REJECT, RETRACTED, WITHDRAWN = "keep", "reject", "retracted", "withdrawn"
CHECK_SERVICE = "crossref check"     # the retraction check's Crossref reads, counted apart
MAX_FOLLOWS = 2

# A peer-review DOI's suffix: RSC and Wiley (`/v2/review1`, `/response1`, `/decision1`), PeerJ (`/reviews/1`),
# `.pr1` forms, and two that are only reviews under their publisher's prefix: PLOS (`.r001`) and eLife
# sub-articles (`.sa1`); elsewhere such endings can be part of an article's own DOI.
REVIEW_SUFFIX = re.compile(r"(?:/v\d+)?/(?:review|response|decision)\d+$|\.pr\d+$|/reviews?/\d+$"
                           r"|^10\.1371/.*\.r\d{3}$|^10\.7554/.*\.sa\d+$", re.I)
# A component's suffix: PLOS figures, tables and supplementary files (`.g001`, `.t002`, `.s001`, `.sd001`), only
# under PLOS's prefix (`.e22204` ends many Heliyon articles' DOIs, for one).
COMPONENT_SUFFIX = re.compile(r"^10\.1371/.*\.(?:g|t|s|sd)\d{3,}$", re.I)
_PLOS_TAIL = re.compile(r"\.(?:g|t|s|sd)\d{3,}$|\.r\d{3}$", re.I)
REVIEW_TYPES = frozenset({"peer-review", "peer_review"})
COMPONENT_TYPES = frozenset({"component", "supplementary-materials"})
DATASET_TYPES = frozenset({"dataset", "database"})
PDB_PREFIX = "10.2210/"


@dataclass(frozen=True)
class Checked:
    """`verdict` keep (with the paper's record), reject (try the next resolver step), retracted or withdrawn
    (the listing is ignored). `note` says what was followed; `followed_from` is the DOI read before following."""

    verdict: str
    rec: Optional[Record] = None
    note: str = ""
    followed_from: Optional[str] = None


def _ids(value: Any) -> Tuple[str, ...]:
    """The DOIs in one Crossref relation list."""
    out = []
    for r in value or []:
        if isinstance(r, dict) and str(r.get("id-type") or "").lower() == "doi" and r.get("id"):
            doi = normalize_doi(str(r["id"]))
            if doi:
                out.append(doi)
    return tuple(out)


def is_review(rec: Record) -> bool:
    doi = rec.cand.doi or ""
    return rec.work_type in REVIEW_TYPES or bool(REVIEW_SUFFIX.search(doi))


def is_component(rec: Record) -> bool:
    return rec.work_type in COMPONENT_TYPES or bool(COMPONENT_SUFFIX.search(rec.cand.doi or ""))


def is_dataset(rec: Record) -> bool:
    return rec.work_type in DATASET_TYPES or (rec.cand.doi or "").startswith(PDB_PREFIX)


def _needs_crossref(rec: Record) -> bool:
    # Following needs Crossref's relations or notices; OpenAlex's type says when to ask.
    return is_review(rec) or is_component(rec) or rec.work_type in NOTICE_TYPES | RETRACTION_TYPES | {"editorial"}


def _first_registered(reg: Registry, dois: Iterable[str]) -> Optional[Record]:
    for doi in dois:
        rec = reg.lookup(doi)
        if rec is not None:
            return rec
    return None


_STRIP_REVIEW = re.compile(r"(?:/v\d+)?/(?:review|response|decision)\d+$|\.pr\d+$|/reviews?/\d+$|\.sa\d+$|"
                           r"\.r\d{3}$", re.I)


def _strip(doi: str, pattern: "re.Pattern[str]") -> Optional[str]:
    cut = pattern.sub("", doi)
    return cut if cut != doi and "/" in cut else None


def _target(reg: Registry, rec: Record) -> Tuple[Optional[Record], str, bool]:
    """(the record this one leads to, what was followed, whether it must be followed at all)."""
    doi = rec.cand.doi or ""
    if is_review(rec):
        stripped = _strip(doi, _STRIP_REVIEW)
        found = _first_registered(reg, _ids(rec.relation.get("is-review-of")) + ((stripped,) if stripped else ()))
        return found, "followed from review", True
    notices = [(d, t) for d, t in rec.update_to if t not in RETRACTION_TYPES | WITHDRAWAL_TYPES]
    if notices or rec.work_type in NOTICE_TYPES:
        return _first_registered(reg, [d for d, _ in notices]), "followed from notice", True
    if is_component(rec):
        stripped = _strip(doi, _PLOS_TAIL) or (doi.rsplit("/", 1)[0] if doi.count("/") > 1 else None)
        parents = _ids(rec.relation.get("is-part-of")) + _ids(rec.relation.get("is-supplement-to"))
        found = _first_registered(reg, parents + ((stripped,) if stripped else ()))
        return found, "parent of component", True
    return None, "", False


_WHAT = {"followed from review": "review", "followed from notice": "notice", "parent of component": "component"}


def check(reg: Registry, rec: Record) -> Checked:
    """The record checked and followed (module docstring)."""
    first = rec.cand.doi
    notes: List[str] = []
    for _ in range(MAX_FOLLOWS + 1):
        if is_dataset(rec):
            return Checked(REJECT, note="dataset", followed_from=first if notes else None)
        # Crossref's record is read for every DOI kept, not only when OpenAlex's type asks for it: its
        # `updated-by` is where a retraction or withdrawal is most reliably recorded. Those reads are counted apart
        # ("crossref check"), so a pass reports what the check costs.
        rec = reg.with_crossref(rec, "crossref" if _needs_crossref(rec) else CHECK_SERVICE)
        kinds = {t for _, t in rec.update_to}
        if rec.work_type in WITHDRAWAL_TYPES or kinds & WITHDRAWAL_TYPES or rec.withdrawn:
            return Checked(WITHDRAWN, note=WITHDRAWN)
        if rec.work_type in RETRACTION_TYPES or kinds & RETRACTION_TYPES or rec.retracted:
            return Checked(RETRACTED, note=RETRACTED)
        target, note, follows = _target(reg, rec)
        if not follows:
            return Checked(KEEP, rec, "; ".join(notes), first if notes else None)
        if target is None:
            return Checked(REJECT, note=f"{_WHAT[note]} with no paper found", followed_from=first)
        notes.append(note)
        rec = target
    return Checked(REJECT, note="follow chain too long", followed_from=first)


__all__ = ["Checked", "KEEP", "REJECT", "RETRACTED", "WITHDRAWN", "check", "is_component", "is_dataset", "is_review"]
