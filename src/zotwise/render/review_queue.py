"""Near-miss detection for concepts_review.tsv: concept names that may be the same and were not merged.

Near-misses never merge. This only emits candidate pairs for pass 2.

Comparing every pair of entries grows with the square of the vocabulary (audit S-1), so the pairs are
blocked first: `candidate_pairs` keeps only pairs that could pass one of the three tests, each by a
condition every passing pair must meet, and `near_miss_reason` then decides exactly as before. The
rows are therefore the same as comparing every pair.
"""

import logging
from collections import defaultdict
from typing import Dict, FrozenSet, Iterable, List, Optional, Sequence, Set, Tuple

from .concepts import ConceptEntry
from .merges import is_suppressed

logger = logging.getLogger(__name__)

HEADER = [
    "left", "right", "reason", "score", "left_papers", "right_papers",
    "left_kinds", "right_kinds", "left_example", "right_example",
]


def _levenshtein(a: str, b: str, cap: int) -> int:
    """Edit distance, returning cap + 1 as soon as it is certain to exceed cap."""
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]


def _initialism_match(a: List[str], b: List[str]) -> bool:
    """Token-level acronym test.

    Strip the shared leading and trailing tokens. The remaining middles must be
    exactly one token on one side and a contiguous run of two or more tokens on
    the other, whose initials spell that token: `cm sepharose ff` against
    `cm sepharose fast flow`. A dropped or added token (`sp sepharose` against
    `sp sepharose fast flow`) leaves an empty middle and does not fire.
    """
    prefix = 0
    while prefix < min(len(a), len(b)) and a[prefix] == b[prefix]:
        prefix += 1
    suffix = 0
    while suffix < min(len(a), len(b)) - prefix and a[-1 - suffix] == b[-1 - suffix]:
        suffix += 1
    mid_a, mid_b = a[prefix:len(a) - suffix], b[prefix:len(b) - suffix]
    for short, run in ((mid_a, mid_b), (mid_b, mid_a)):
        if len(short) == 1 and len(run) >= 2 and short[0] == "".join(t[0] for t in run):
            return True
    return False


def near_miss_reason(a: str, b: str) -> Optional[Tuple[str, float]]:
    """Return (reason, score) when two normalized keys clear the near-miss test.

    Closed reason set: plural, acronym_expansion, edit_distance. No reason
    may name a difference normalization already eliminates (case, hyphen,
    diacritics after NFKC), because the test only ever sees pairs normalization
    did not unify. Checked most specific first, so an -es plural that is also
    within edit distance 2 is reported as a plural.
    """
    longest = max(len(a), len(b))
    for x, y in ((a, b), (b, a)):
        # -s plurals already merged at normalization when the singular exists.
        if x == y + "es" or (x.endswith("ies") and x[:-3] + "y" == y):
            return "plural", 1.0
    if _initialism_match(a.split(), b.split()):
        return "acronym_expansion", 1.0
    if len(a) >= 8 and len(b) >= 8:
        dist = _levenshtein(a, b, cap=2)
        if dist <= 2:
            return "edit_distance", round(1 - dist / longest, 3)
    return None


EDIT_MIN, EDIT_CAP = 8, 2      # near_miss_reason's edit-distance rule: both keys 8+ characters, distance <= 2


def _plural_pairs(index: Dict[str, int]) -> Iterable[Tuple[int, int]]:
    # The plural test is exact string arithmetic: look the other spelling up.
    for key, i in index.items():
        for other in (key + "es", key[:-3] + "y" if key.endswith("ies") else None):
            j = index.get(other) if other else None
            if j is not None:
                yield i, j


def _acronym_pairs(keys: Sequence[str]) -> Iterable[Tuple[int, int]]:
    # An acronym match needs a whole token of one key to equal the initials of a run of 2+ tokens of the
    # other (_initialism_match): index every run's initials, then look each token up.
    by_initials: Dict[str, Set[int]] = defaultdict(set)
    for j, key in enumerate(keys):
        tokens = key.split()
        for start in range(len(tokens)):
            for stop in range(start + 2, len(tokens) + 1):
                by_initials["".join(t[0] for t in tokens[start:stop])].add(j)
    for i, key in enumerate(keys):
        for token in set(key.split()):
            for j in by_initials.get(token, ()):
                if j != i:
                    yield i, j


def _segments(length: int) -> List[Tuple[int, int]]:
    """EDIT_CAP + 1 contiguous pieces covering a key of this length: (start, stop)."""
    cuts = [length * n // (EDIT_CAP + 1) for n in range(EDIT_CAP + 2)]
    return list(zip(cuts, cuts[1:]))


def _edit_pairs(keys: Sequence[str]) -> Iterable[Tuple[int, int]]:
    # Pigeonhole: cut a key into EDIT_CAP + 1 pieces. Within EDIT_CAP edits, at least one piece is
    # untouched and appears in the other key exactly, shifted by at most EDIT_CAP. Index every key's
    # pieces by (length, piece number, text), then probe each key at every nearby length and shift.
    index: Dict[Tuple[int, int, str], Set[int]] = defaultdict(set)
    for j, key in enumerate(keys):
        if len(key) >= EDIT_MIN:
            for n, (start, stop) in enumerate(_segments(len(key))):
                index[(len(key), n, key[start:stop])].add(j)
    for i, key in enumerate(keys):
        if len(key) < EDIT_MIN:
            continue
        for length in range(max(EDIT_MIN, len(key) - EDIT_CAP), len(key) + EDIT_CAP + 1):
            for n, (start, stop) in enumerate(_segments(length)):
                for shift in range(-EDIT_CAP, EDIT_CAP + 1):
                    at = start + shift
                    if at < 0 or at + (stop - start) > len(key):
                        continue
                    for j in index.get((length, n, key[at:at + stop - start]), ()):
                        if j != i:
                            yield i, j


def candidate_pairs(ordered: Sequence[ConceptEntry]) -> Set[Tuple[int, int]]:
    """Index pairs (i < j) into `ordered` that could pass near_miss_reason; every pair that does is here."""
    keys = [e.key for e in ordered]
    found = set()
    for i, j in (*_plural_pairs({k: n for n, k in enumerate(keys)}), *_acronym_pairs(keys), *_edit_pairs(keys)):
        found.add((min(i, j), max(i, j)))
    return found


def build_review_rows(
    entries: Dict[str, ConceptEntry],
    related: Optional[Set[FrozenSet[str]]] = None,
) -> List[List[str]]:
    """All near-miss pairs between distinct entries, sorted for a stable diff.

    The example columns carry each side's first paper in paper order (Zotero date_added, then
    item key; the item key replaced the citekey).

    Pairs recorded as `relate` in concepts_merges.yaml are suppressed: that is
    the durable "considered, declined" record, so pass 2 never re-decides them.
    """
    ordered = sorted((e for e in entries.values() if e.stems), key=lambda e: e.key)
    rows: List[List[str]] = []
    # In (i, j) order, the order the all-pairs loop met them, so the stable sort below ties the same way.
    for i, j in sorted(candidate_pairs(ordered)):
        left, right = ordered[i], ordered[j]
        hit = near_miss_reason(left.key, right.key)
        if hit is None:
            continue
        if related and is_suppressed(left, right, related):
            logger.info("review: %r / %r suppressed by relate", left.canonical, right.canonical)
            continue
        a, b = sorted((left, right), key=lambda e: e.canonical.casefold())
        rows.append([
            a.canonical, b.canonical, hit[0], f"{hit[1]:.3f}",
            str(len(a.stems)), str(len(b.stems)), ",".join(a.kinds), ",".join(b.kinds),
            a.stems[0], b.stems[0],
        ])
    rows.sort(key=lambda row: (row[0].casefold(), row[1].casefold()))
    return rows
