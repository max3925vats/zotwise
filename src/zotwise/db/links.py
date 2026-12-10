"""concept_links and concept_cooccurrence: the rows of the two concept-to-concept tables.

Links are the merges file's `broader` and `relate` decisions as pass A applied them: a link is kept only
when concepts.yaml carries it (so a name pass A skipped is skipped here too), with the deciding entry's
`decided_by` and `confidence`. Co-occurrence counts papers per pair of concepts, from paper_concepts,
which is already after merges.
"""

from itertools import combinations
from typing import Any, Dict, Iterable, List, Sequence, Set, Tuple

from ..consolidate.deciders import decider
from ..render.concepts import ConceptIndex

Link = Tuple[str, str, str, Any, Any]


def link_rows(entries: Sequence[Dict[str, Any]], merges: Sequence[Dict[str, Any]], index: ConceptIndex) -> List[Link]:
    """(from_key, to_key, type, decided_by, confidence): `broader` means to is broader than from; `related`
    gets one row each way. The first decision giving a link supplies its provenance."""
    applied: Set[Tuple[str, str, str]] = set()
    for e in entries:
        for name in e.get("broader") or []:
            applied.add((e["canonical"], name, "broader"))
        for name in e.get("related") or []:
            applied.add((e["canonical"], name, "related"))
    rows: List[Link] = []
    seen: Set[Tuple[str, str, str]] = set()

    def add(low: str, high: str, kind: str, row: Dict[str, Any]) -> None:
        a, b = index.resolve(low), index.resolve(high)
        if a is None or b is None or (a, b, kind) not in applied or (a, b, kind) in seen:
            return
        seen.add((a, b, kind))
        rows.append((index.concept_key(a), index.concept_key(b), kind, decider(row.get("decided_by")),
                     row.get("confidence")))

    for row in merges:
        if "broader" in row:
            for name in row["narrower"]:
                add(name, row["broader"], "broader", row)
        elif "relate" in row:
            for a, b in combinations(row["relate"], 2):
                add(a, b, "related", row)
                add(b, a, "related", row)
    return rows


def cooccurrence_rows(paper_concepts: Iterable[Sequence[Any]]) -> List[Tuple[str, str, int]]:
    """(key_a, key_b, shared) for every pair of concepts sharing at least one paper; paper_concepts rows
    start (item_key, concept_key, ...)."""
    by_paper: Dict[str, Set[str]] = {}
    for row in paper_concepts:
        by_paper.setdefault(row[0], set()).add(row[1])
    counts: Dict[Tuple[str, str], int] = {}
    for keys in by_paper.values():
        for pair in combinations(sorted(keys), 2):
            counts[pair] = counts.get(pair, 0) + 1
    return [(a, b, n) for (a, b), n in sorted(counts.items())]
