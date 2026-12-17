"""Checks on proposals.yaml before anything is applied.

A file that does not parse fails the run. Otherwise each entry that fails a check is dropped with its
reason and the rest go on. In order: the merges-file entry validation plus `confidence` and `evidence`; every name in
the vocabulary; nothing settled in decisions.yaml or rejected.yaml repeated or contradicted; no two
proposals contradicting each other; no broader cycle with the existing and proposed relations together.
"""

from dataclasses import dataclass, field
from itertools import combinations
from typing import Any, Dict, FrozenSet, List, Optional, Sequence, Set, Tuple

from ruamel.yaml import YAML

from ..render.concepts import ConceptIndex, normalize
from ..render.merges import entry_problem, find_cycle

CONFIDENCES = ("high", "medium", "low")


class ProposalsUnreadable(Exception):
    """proposals.yaml does not parse, or its top level is not a list: the run fails, nothing applied."""


@dataclass
class Checked:
    kept: List[Dict[str, Any]] = field(default_factory=list)
    dropped: List[Tuple[Dict[str, Any], str]] = field(default_factory=list)


def parse_proposals(text: str) -> List[Any]:
    try:
        rows = YAML(typ="safe", pure=True).load(text)
    except Exception as exc:  # ruamel raises several unrelated error types
        raise ProposalsUnreadable(f"proposals.yaml does not parse: {str(exc).splitlines()[0] if str(exc) else exc}") \
            from None
    if rows is None:
        return []
    if not isinstance(rows, list):
        raise ProposalsUnreadable("proposals.yaml: top level must be a list")
    return rows


def verb(entry: Dict[str, Any]) -> str:
    return "absorb" if "absorb_into" in entry else "broader" if "broader" in entry else "relate"


def _ends(entry: Dict[str, Any]) -> Tuple[List[str], List[str]]:
    """(the one side, the other side) of an entry; relate has every name on both sides."""
    if "absorb_into" in entry:
        return [entry["absorb_into"]], list(entry["absorb"])
    if "broader" in entry:
        return [entry["broader"]], list(entry["narrower"])
    return list(entry["relate"]), list(entry["relate"])


class Resolver:
    """Names to canonical names through concepts.yaml (canonical, aliases, the trailing-s rule): after
    the merges already applied, so an absorbed name is its target."""

    def __init__(self, entries: Sequence[Dict[str, Any]]) -> None:
        self.index = ConceptIndex(list(entries))
        self.broader_edges = {(e["canonical"], b) for e in entries for b in e.get("broader") or []}

    def known(self, name: str) -> Optional[str]:
        return self.index.resolve(name)

    def __call__(self, name: str) -> str:
        # A settled entry may name something no longer in the corpus; its normalized form still compares.
        return self.index.resolve(name) or normalize(name)

    def pairs(self, entry: Dict[str, Any]) -> Set[FrozenSet[str]]:
        one, other = _ends(entry)
        if "relate" in entry:
            return {frozenset((self(a), self(b))) for a, b in combinations(one, 2)}
        return {frozenset((self(a), self(b))) for a in one for b in other}


NOT_TEXT = "a name is not text (an unquoted comma in a list?)"


def _name_not_text(entry: Dict[str, Any]) -> bool:
    """True when a name YAML read as something other than a string. The usual cause is a model writing a
    chemical name with a comma into a flow list unquoted: `[1,2-diaminoethane]` reads as 1 and '2-diaminoethane'.
    A list key that is not a list at all is a shape problem, left to the entry validation's own reason."""
    for key in ("absorb_into", "broader"):
        if key in entry and not isinstance(entry[key], str):
            return True
    return any(isinstance(entry.get(key), list) and not all(isinstance(n, str) for n in entry[key])
               for key in ("absorb", "narrower", "relate"))


def _problem(entry: Any) -> str:
    if not isinstance(entry, dict):
        return "not a mapping"
    if _name_not_text(entry):
        return NOT_TEXT
    why = entry_problem(entry)
    if why:
        return why
    if entry.get("confidence") not in CONFIDENCES:
        return f"confidence must be one of {', '.join(CONFIDENCES)}"
    ev = entry.get("evidence")
    if not isinstance(ev, list) or not ev or not all(isinstance(x, str) for x in ev):
        return "evidence must be a non-empty list of paper labels"
    return ""


def _settled(entry: Dict[str, Any], r: Resolver, absorbed: Set[str],
             decided: Dict[FrozenSet[str], str]) -> str:
    for pair in r.pairs(entry):
        if len(pair) == 1:
            return "its names are already one concept"
        if pair in decided:
            return f"pair already decided in {decided[pair]}: {' / '.join(sorted(pair))}"
    if "absorb_into" in entry:
        again = [n for n in [entry["absorb_into"], *entry["absorb"]] if normalize(n) in absorbed]
        if again:
            return f"already absorbed in decisions.yaml: {', '.join(again)}"
    return ""


def _contradictions(entries: List[Dict[str, Any]], r: Resolver) -> Dict[int, str]:
    """Positions to drop, with why: a name absorbed into two targets, an absorbed name kept apart from its own
    survivor (the absorb and the other entry both dropped), one pair in two verbs (both dropped), or a repeat
    of an earlier proposal.

    A broader or relate entry is read through the file's own absorbs first: a name
    absorbed elsewhere in the file refers to its survivor, so only a real contradiction drops anything.
    """
    bad: Dict[int, str] = {}
    target_of: Dict[str, Tuple[str, int]] = {}
    for i, e in enumerate(entries):
        if "absorb_into" in e:
            for name in e["absorb"]:
                prev = target_of.setdefault(r(name), (r(e["absorb_into"]), i))
                if prev[0] != r(e["absorb_into"]):
                    bad[i] = bad[prev[1]] = f"{name!r} absorbed into two targets (entries {prev[1] + 1}, {i + 1})"

    def survivor(name: str) -> Tuple[str, List[int]]:
        """The name's survivor through the file's absorbs, and the absorb entries that took it there."""
        key, via = r(name), []
        while key in target_of and target_of[key][1] not in via and target_of[key][0] != key:
            key, j = target_of[key]
            via.append(j)
        return key, via

    resolved: Dict[int, Set[FrozenSet[str]]] = {}
    for i, e in enumerate(entries):
        if "absorb_into" in e:
            resolved[i] = r.pairs(e)
            continue
        one, other = _ends(e)
        pairs: Set[FrozenSet[str]] = set()
        for a, b in (combinations(one, 2) if "relate" in e else ((a, b) for a in one for b in other)):
            (ra, via_a), (rb, via_b) = survivor(a), survivor(b)
            if ra == rb:
                for j in via_a + via_b:
                    bad[j] = f"{a!r} and {b!r} absorbed into one name in entry {j + 1} and kept separate in entry {i + 1}"
                bad[i] = f"{a!r} and {b!r} absorbed into one name and kept separate in entry {i + 1}"
            pairs.add(frozenset((ra, rb)))
        resolved[i] = pairs
    seen: Dict[FrozenSet[str], Tuple[str, int]] = {}
    for i, e in enumerate(entries):
        for pair in resolved[i]:
            prev = seen.setdefault(pair, (verb(e), i))
            if prev[1] == i:
                continue
            if prev[0] != verb(e):
                bad[i] = bad[prev[1]] = f"{' / '.join(sorted(pair))} in two verbs (entries {prev[1] + 1}, {i + 1})"
            else:
                bad.setdefault(i, f"repeats entry {prev[1] + 1}")
    return bad


def names_of(entry: Dict[str, Any]) -> List[str]:
    one, other = _ends(entry)
    return list(dict.fromkeys(one + other))


def _cycles(entries: List[Dict[str, Any]], r: Resolver) -> Dict[int, str]:
    """Absorbs first, then broader relations, each added in turn to the existing relations; one that
    closes a cycle (a name broader than itself included) is dropped."""
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    edges: Set[Tuple[str, str]] = set(r.broader_edges)
    bad: Dict[int, str] = {}

    def cycle(extra: Set[Tuple[str, str]], merged: Dict[str, str]) -> Optional[List[str]]:
        def f(x: str) -> str:
            while merged.get(x, x) != x:
                x = merged[x]
            return x
        mapped = {(f(a), f(b)) for a, b in edges | extra}
        if any(a == b for a, b in mapped):
            return ["self"]
        return find_cycle(mapped)

    for i, e in enumerate(entries):
        if "absorb_into" in e:
            trial = dict(parent)
            for name in e["absorb"]:
                trial[find(r(name))] = find(r(e["absorb_into"]))
            if cycle(set(), trial):
                bad[i] = "would make a broader cycle once absorbed"
            else:
                parent = trial
    for i, e in enumerate(entries):
        if "broader" in e:
            new = {(r(n), r(e["broader"])) for n in e["narrower"]}
            found = cycle(new, parent)
            if found:
                bad[i] = "broader cycle with the existing and proposed relations"
            else:
                edges |= new
    return bad


def check(proposals: Sequence[Any], vocabulary: Sequence[Dict[str, Any]], decisions: Sequence[Dict[str, Any]],
          rejected: Sequence[Dict[str, Any]]) -> Checked:
    r = Resolver(vocabulary)
    absorbed = {normalize(n) for d in decisions if "absorb_into" in d for n in d.get("absorb") or []}
    decided: Dict[FrozenSet[str], str] = {}
    for source, rows in (("rejected.yaml", rejected), ("decisions.yaml", decisions)):
        for d in rows:
            if isinstance(d, dict) and not entry_problem({k: v for k, v in d.items() if k in _MERGE_KEYS}):
                for pair in r.pairs(d):
                    decided[pair] = source
    out = Checked()
    alive: List[Dict[str, Any]] = []
    for entry in proposals:
        why = _problem(entry)
        if not why:
            missing = [n for n in names_of(entry) if r.known(n) is None]
            why = f"not in the vocabulary: {', '.join(missing)}" if missing else ""
        if not why:
            why = _settled(entry, r, absorbed, decided)
        if why:
            out.dropped.append((entry, why))
        else:
            alive.append(entry)
    for step in (_contradictions, _cycles):
        bad = step(alive, r)
        out.dropped += [(e, bad[i]) for i, e in enumerate(alive) if i in bad]
        alive = [e for i, e in enumerate(alive) if i not in bad]
    out.kept = alive
    return out


# A pending or rejected entry carries id and proposed_by besides its merges-file keys.
_MERGE_KEYS = {"absorb_into", "absorb", "broader", "narrower", "relate", "reason", "evidence", "decided_by",
                "confidence"}
