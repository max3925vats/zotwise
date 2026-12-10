"""Which concepts have something due, and why.

Summary: new when the concept has `summary_min_papers` papers and no stored summary; refresh when at least
`summary_refresh_min_added` papers have joined since it was written (papers leaving never count). Explainer:
new when there is none, or when the concept has `explainer_long_min_papers` papers and only a short one;
otherwise never refreshed. A rename alone changes nothing (the stored text follows the concept key). After a
merge the survivor's text, or the absorbed name's that carries over, counts as stored.
`--concepts`, `--explainers` and `--all` make parts due explicitly.
"""

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

from ..config import Config
from .keys import carried_explainer, carried_summary, stale
from .library import Concept, Library, library_merged
from .store import EXPLAINER, LONG, SHORT, SUMMARY, Current

NEW, REFRESH, EXPLICIT = "new", "refresh", "explicit"
# The summary cites a paper that left the corpus or was extracted again, so it may no longer be true.
STALE = "stale"


@dataclass(frozen=True)
class Due:
    concept: Concept
    summary: Optional[str]        # NEW, REFRESH, STALE, EXPLICIT, or None when not due
    explainer: Optional[str]      # NEW, EXPLICIT, or None
    tier: str                     # the explainer tier the concept's paper count gives: LONG or SHORT
    added: int = 0                # papers joined since the stored summary was written

    @property
    def parts(self) -> str:
        """`summary`, `explainer` or `both`, as concepts.tsv writes it."""
        if self.summary and self.explainer:
            return "both"
        return SUMMARY if self.summary else EXPLAINER

    @property
    def is_new(self) -> bool:
        """Run order: new before refresh. An explicit part with no stored text is new too."""
        return NEW in (self.summary, self.explainer)

    def reason(self) -> str:
        bits = []
        if self.summary:
            bits.append(f"summary {self.summary}" + (f" (+{self.added} papers)" if self.summary == REFRESH else "")
                        + (" (cites a paper that left the corpus or was extracted again)"
                           if self.summary == STALE else ""))
        if self.explainer:
            bits.append(f"explainer {self.explainer} ({self.tier})")
        return ", ".join(bits)


class DueError(Exception):
    """A name given with --concepts that is not a concept, or not one with enough papers."""


def tier(count: int, cfg: Config) -> Optional[str]:
    if count >= cfg.explainer_long_min_papers:
        return LONG
    if count >= cfg.summary_min_papers:
        return SHORT
    return None


def _by_rule(c: Concept, current: Current, cfg: Config, merged: Dict[str, Tuple[str, ...]],
             corpus: Optional[Mapping[str, str]] = None) -> Tuple[Optional[str], Optional[str], int]:
    summary, explainer, added = None, None, 0
    names = merged.get(c.key, ())
    stored = carried_summary(current, c.key, names, c.papers)
    if stored is None:
        summary = NEW
    else:
        # Only additions count: a merge moving papers away never rewrites a summary.
        added = len(set(c.papers) - set(stored.papers))
        if added >= cfg.summary_refresh_min_added:
            summary = REFRESH
        elif stale(stored, corpus):
            summary = STALE
    # A carried-over short explainer becomes due as long when the merged concept reaches the long tier.
    ex = carried_explainer(current, c.key, names)
    if ex is None or (tier(c.count, cfg) == LONG and ex.explainer_kind == SHORT):
        explainer = NEW
    return summary, explainer, added


def order(due: Sequence[Due]) -> List[Due]:
    """New before refresh, then most papers first; name last, so the order is stable."""
    return sorted(due, key=lambda d: (not d.is_new, -d.concept.count, d.concept.canonical.casefold(),
                                      d.concept.canonical))


def name_problems(lib: Library, cfg: Config, names: Sequence[str]) -> List[Tuple[str, str]]:
    """(name, why) for each name given with --concepts that is not a qualifying concept, in the order given.
    The one resolver for named concepts: `--concepts` and the `--parse-only` check of a groups file
    (scripts/auto_run.sh --groups) both use it."""
    problems = []
    for name in names:
        c = lib.by_name(name)
        if c is None:
            problems.append((name, "is not a concept in concepts.yaml"))
        elif c.count < cfg.summary_min_papers:
            problems.append((name, f"has {c.count} paper(s), below summary_min_papers ({cfg.summary_min_papers})"))
    return problems


def due_concepts(lib: Library, current: Current, cfg: Config, names: Sequence[str] = (),
                 explainers: bool = False, every: bool = False) -> List[Due]:
    """The due concepts in run order. With `names` only those, with `every` every qualifying concept,
    their summaries due explicitly (and their explainers with `explainers`); otherwise by rule.

    Raises:
        DueError: A name that is not a concept, or a concept below `summary_min_papers`.
    """
    qualifying = [c for c in lib.concepts.values() if c.count >= cfg.summary_min_papers]
    if names:
        problems = name_problems(lib, cfg, names)
        if problems:
            raise DueError("; ".join(f"{name!r} {why}" for name, why in problems))
        chosen: List[Concept] = []
        for name in names:
            c = lib.by_name(name)
            if c is not None and c not in chosen:     # never None here: name_problems found no problem
                chosen.append(c)
    else:
        chosen = qualifying
    merged = library_merged(current.keys(), lib)
    out = []
    for c in chosen:
        summary, explainer, added = _by_rule(c, current, cfg, merged, lib.stamps)
        if names or every:
            # Explicit: the rule's own reason when it has one, so a new part still reads as new.
            summary = summary or EXPLICIT
            explainer = (explainer or EXPLICIT) if explainers else explainer
        if summary or explainer:
            out.append(Due(c, summary, explainer, tier(c.count, cfg) or SHORT, added))
    return order(out)
