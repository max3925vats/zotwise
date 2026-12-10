"""Concept connections: the `## Connections` section of a hub, from merges and co-occurrence.

Broader, Narrower and Related come from the lists pass A writes into concepts.yaml from the merges file.
Often with is computed here from the papers each concept shares with others, after merges (the carrying
papers are resolved through concepts.yaml). Pure functions; no file access.
"""

from collections import Counter
from itertools import combinations
from typing import Any, Callable, Dict, Iterable, List, Mapping, Sequence, Tuple

OFTEN_MIN_SHARED = 2
OFTEN_MAX = 5
LINE_LABELS = (("broader", "Broader"), ("narrower", "Narrower"), ("related", "Related"))


def _name_order(name: str) -> Tuple[str, str]:
    return (name.casefold(), name)


def cooccurrence(papers_by_concept: Mapping[str, Iterable[str]]) -> Dict[Tuple[str, str], int]:
    """Every pair of canonical names sharing at least one paper, with the count of shared papers.
    Each pair once, its names in name order."""
    concepts_by_paper: Dict[str, List[str]] = {}
    for canonical, papers in papers_by_concept.items():
        for paper in set(papers):
            concepts_by_paper.setdefault(paper, []).append(canonical)
    counts: Counter = Counter()
    for names in concepts_by_paper.values():
        for a, b in combinations(sorted(set(names), key=_name_order), 2):
            counts[(a, b)] += 1
    return dict(counts)


def often_with(pairs: Mapping[Tuple[str, str], int]) -> Dict[str, List[Tuple[str, int]]]:
    """Often with, per canonical name: at least 2 shared papers, at most 5, by shared papers
    then name."""
    partners: Dict[str, List[Tuple[str, int]]] = {}
    for (a, b), count in pairs.items():
        if count >= OFTEN_MIN_SHARED:
            partners.setdefault(a, []).append((b, count))
            partners.setdefault(b, []).append((a, count))
    return {name: sorted(found, key=lambda p: (-p[1], *_name_order(p[0])))[:OFTEN_MAX]
            for name, found in partners.items()}


def connections_section(entry: Mapping[str, Any], often: Sequence[Tuple[str, int]],
                        link: Callable[[str], str]) -> str:
    """The `## Connections` section of one hub, or '' when every line would be empty. `link` turns a
    canonical name into its path link."""
    lines = []
    for key, label in LINE_LABELS:
        names = sorted((str(n) for n in entry.get(key) or []), key=_name_order)
        if names:
            lines.append(f"**{label}:** {', '.join(link(n) for n in names)}")
    if often:
        lines.append("**Often with:** " + ", ".join(f"{link(n)} ({c})" for n, c in often))
    return "## Connections\n\n" + "\n".join(lines) if lines else ""
