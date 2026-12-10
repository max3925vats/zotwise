"""Stored text follows its concept through a rename, and carries over to the survivor of a merge.

Kept apart from library.py so pass C can use it without importing the render passes back.
"""

from typing import Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..render.concepts import normalize
from .store import EXPLAINER, SUMMARY, Current, Stored


def spellings(names: Sequence[str]) -> List[str]:
    """Normalized forms of every name a concept carries, each also without a trailing s."""
    forms = []
    for name in names:
        norm = normalize(name)
        forms.append(norm)
        if norm.endswith("s"):
            forms.append(norm[:-1])
    return forms


Concept = Tuple[str, Sequence[str], Sequence[str]]    # (concept key, its names, its papers' item keys)


def _owners(concepts: Sequence[Concept]) -> Dict[str, List[str]]:
    """Normalized spelling -> the current concept keys carrying it."""
    owners: Dict[str, List[str]] = {}
    for key, names, _ in concepts:
        for form in set(spellings(names)):
            owners.setdefault(form, []).append(key)
    return owners


def key_moves(stored: Mapping[str, Sequence[str]], concepts: Sequence[Concept]) -> Dict[str, str]:
    """Renamed only (a new name, the same papers): a stored key that is no longer a concept key
    moves to the one current concept that carries it as a spelling, has no text of its own, and has exactly
    the papers the text was written from. Anything else, such as a merge that brought papers in, leaves the
    text where it is and the concept due as new. `stored` is stored key -> the papers its text was written
    from."""
    current = {key for key, _, _ in concepts}
    papers = {key: set(ps) for key, _, ps in concepts}
    owners = _owners(concepts)
    moves: Dict[str, str] = {}
    taken = set(stored)
    for old, written in stored.items():
        if old in current:
            continue
        found = owners.get(old, [])
        if len(found) == 1 and found[0] not in taken and papers[found[0]] == set(written):
            moves[old] = found[0]
            taken.add(found[0])
    return moves


def absorbed(stored: Iterable[str], concepts: Sequence[Concept],
             moves: Optional[Mapping[str, str]] = None) -> Dict[str, Tuple[str, ...]]:
    """Merged: current concept key -> the stored keys of the names it absorbed. A stored key is
    an absorbed name when it is no current concept's key, does not follow a rename (`moves`, old -> new),
    and is a spelling of exactly one current concept: an absorb leaves the absorbed name as an alias of
    the survivor."""
    current = {key for key, _, _ in concepts}
    owners = _owners(concepts)
    found: Dict[str, List[str]] = {}
    for old in sorted(stored):
        if old in current or old in (moves or {}):
            continue
        keys = owners.get(old, [])
        if len(keys) == 1:
            found.setdefault(keys[0], []).append(old)
    return {k: tuple(v) for k, v in found.items()}


def _most_papers(current: Current, keys: Sequence[str], part: str) -> Optional[Stored]:
    """The part stored under the key whose text was written from the most papers; ties go to the first key."""
    best: Optional[Stored] = None
    for key in keys:
        s = current.get(key, part)
        if s is not None and (best is None or len(s.papers) > len(best.papers)):
            best = s
    return best


def carried_explainer(current: Current, own: str, merged: Sequence[str]) -> Optional[Stored]:
    """The concept's explainer: its own (stored under `own`), else the absorbed name's with the most papers.
    Never rewritten by a merge, since an absorb means the names are one concept."""
    return current.get(own, EXPLAINER) or _most_papers(current, merged, EXPLAINER)


def carried_summary(current: Current, own: str, merged: Sequence[str], papers: Collection[str]) -> Optional[Stored]:
    """The summary that stands for the concept until its refresh, and that the refresh rule counts joined
    papers from: its own, else the absorbed name's with the most papers, provided every paper it cites now
    belongs to the concept."""
    mine = current.get(own, SUMMARY)
    if mine is not None:
        return mine
    theirs = _most_papers(current, merged, SUMMARY)
    return theirs if theirs is not None and set(theirs.cited) <= set(papers) else None


def stale(stored: Stored, corpus: Optional[Mapping[str, str]]) -> bool:
    """The summary cites a paper no longer in the corpus (gone from Zotero, or
    held out on its PDF), or one whose extraction changed since it was written: `extracted_at` differs from the
    one stored with it, or, for a summary from before that was stored, is later than its written time.
    `corpus` maps each paper in the corpus to its extracted_at; None (not known) is never stale."""
    if corpus is None:
        return False
    at = dict(stored.cited_at)
    for key in stored.cited:
        if key not in corpus:
            return True
        if key in at:
            if corpus[key] != at[key]:
                return True
        elif corpus[key][:19] > stored.written_at[:19]:
            return True
    return False


def outside_corpus(current: Current, qualifying: Collection[str],
                   corpus: Collection[str]) -> Tuple[Dict[str, List[str]], Dict[str, List[str]]]:
    """Stored summaries citing papers outside the corpus, split in two. First, the
    qualifying concepts' (key in `qualifying`): due as stale. Second, every other stored key (a concept below
    `summary_min_papers`, absorbed, or gone from the index): hidden and never due. Each maps the stored key to
    its cited keys outside `corpus`."""
    due: Dict[str, List[str]] = {}
    hidden: Dict[str, List[str]] = {}
    for key in current.keys():
        stored = current.get(key, SUMMARY)
        outside = sorted(set(stored.cited) - set(corpus)) if stored is not None else []
        if outside:
            (due if key in qualifying else hidden)[key] = outside
    return due, hidden


def shown_summary(stored: Optional[Stored], papers: Collection[str], min_papers: int,
                  corpus: Optional[Mapping[str, str]] = None) -> Optional[Stored]:
    """Below `min_papers` a summary renders only while every paper it cites is still in the
    concept, since it is then still true; it is hidden, never deleted, once it cites one that left. And
    a stale summary (`stale`) is hidden whatever the count, until it is rewritten."""
    if stored is not None and stale(stored, corpus):
        return None
    if stored is None or len(papers) >= min_papers or set(stored.cited) <= set(papers):
        return stored
    return None


def previous_summaries(current: Current, own: str, merged: Sequence[str]) -> List[Stored]:
    """The refresh after a merge: the concept's own stored summary, then every absorbed name's
    with the most papers first. An absorbed name's summary is left out once the concept's own summary was
    written from all its papers, that is, once a refresh after the merge has read it."""
    mine = current.get(own, SUMMARY)
    covered = set(mine.papers) if mine is not None else set()
    theirs = [s for k in merged if (s := current.get(k, SUMMARY)) is not None and not set(s.papers) <= covered]
    theirs.sort(key=lambda s: -len(s.papers))
    return ([mine] if mine is not None else []) + theirs
