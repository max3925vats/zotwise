"""Agreement between consolidate repeats, per arm.

Absorb is compared by pairs of names that end in the same group, whichever
name survives, so a group written in another direction, or split differently, still
agrees for the pairs it shares. Within one repeat, absorb entries that share a name are one group. Broader is
compared by (narrower, broader) pair and relate by unordered pair. A pair of names that one repeat absorbs and
another relates by broader (or relate) is a verb disagreement, listed once, not as two unrelated decisions.

Names are compared through the experiment's own vocabulary.tsv (an alias is its concept), normalized when a
name is not in it. Per verb: the pairs every repeat found, at least two found, one found, with shares; per
repeat: counts and confidences; the verb disagreements; every other pair not found by
every repeat; the tool warnings of each repeat's transcript; and, for a skill
that writes parts (0.2.0), the parts each repeat wrote, from the manifest.
"""

import json
from collections import Counter, defaultdict
from itertools import combinations
from pathlib import Path
from typing import Any, Callable, Dict, FrozenSet, List, Optional, Set, Tuple

from ..consolidate.checks import ProposalsUnreadable, Resolver, parse_proposals
from ..consolidate.groups import group_of, vocabulary_tsv
from ..consolidate.session import OK, PROPOSALS
from ..ingest.tools import CONSOLIDATE_TOOLS, transcript_warning
from ..ingest.transcript import read_transcript
from ..render.concepts import normalize

MANIFEST = "consolidate_manifest.jsonl"
REPORT = "consolidate_report.md"
INPUTS = "consolidate-inputs"
VERBS = ("absorb", "broader", "relate")
RANK = {"high": 0, "medium": 1, "low": 2}
Pair = Tuple[str, str]                 # absorb and relate: sorted; broader: (narrower, broader)
Decision = Tuple[str, Pair]            # (verb, pair)


def _repeat_of(path: Path) -> int:
    return int(path.name.split(".")[1])


def read_repeats(folder: Path) -> Tuple[Dict[int, List[Dict[str, Any]]], Dict[int, str]]:
    """(entries per repeat, why per repeat whose file does not parse)."""
    got: Dict[int, List[Dict[str, Any]]] = {}
    bad: Dict[int, str] = {}
    for path in sorted(folder.glob("proposals.*.yaml"), key=_repeat_of):
        try:
            got[_repeat_of(path)] = [e for e in parse_proposals(path.read_text(encoding="utf-8")) if isinstance(e, dict)]
        except ProposalsUnreadable as exc:
            bad[_repeat_of(path)] = str(exc)
    return got, bad


def _weakest(a: Optional[str], b: Optional[str]) -> Optional[str]:
    return max((a, b), key=lambda c: RANK.get(c or "", 3))


def decisions(entries: List[Dict[str, Any]], name: Callable[[str], str]) -> Dict[Decision, Optional[str]]:
    """One repeat's decisions with their confidence. Absorb entries sharing a name join into one group,
    every pair in it found with the weakest confidence of the entries that made the group."""
    parent: Dict[str, str] = {}

    def find(x: str) -> str:
        while parent.get(x, x) != x:
            x = parent[x]
        return x

    conf_of: Dict[str, Optional[str]] = {}
    out: Dict[Decision, Optional[str]] = {}
    for e in entries:
        if isinstance(e.get("absorb_into"), str) and isinstance(e.get("absorb"), list):
            members = [name(str(n)) for n in group_of(e)]
            root = find(members[0])
            for m in members[1:]:
                other = find(m)
                if other != root:
                    parent[other] = root
                    conf_of[root] = _weakest(conf_of.get(root, "high"), conf_of.pop(other, "high"))
            conf_of[root] = _weakest(conf_of.get(root, "high"), e.get("confidence"))
            for m in members:
                parent.setdefault(m, m)
        elif isinstance(e.get("broader"), str) and isinstance(e.get("narrower"), list):
            for n in e["narrower"]:
                out[("broader", (name(str(n)), name(e["broader"])))] = e.get("confidence")
        elif isinstance(e.get("relate"), list):
            for a, b in combinations(sorted({name(str(n)) for n in e["relate"]}), 2):
                out[("relate", (a, b))] = e.get("confidence")
    groups: Dict[str, Set[str]] = defaultdict(set)
    for m in parent:
        groups[find(m)].add(m)
    for root, group in groups.items():
        for a, b in combinations(sorted(group), 2):
            out[("absorb", (a, b))] = conf_of.get(root)
    return out


def show(d: Decision) -> str:
    v, (a, b) = d
    if v == "broader":
        return f"{b} broader than {a}"
    return f"{v} {a} / {b}"


def _namer(root: Path) -> Tuple[Callable[[str], str], str]:
    """(name to compared name, a line saying which vocabulary was used)."""
    path = root / INPUTS / "vocabulary.tsv"
    if not path.is_file():
        return normalize, f"No {INPUTS}/vocabulary.tsv: names compared normalized."
    return Resolver(vocabulary_tsv(path)), f"Names compared through {INPUTS}/vocabulary.tsv."


def _share(k: int, total: int) -> str:
    return f"{k / total:.2f}" if total else "n/a"


def _tool_lines(folder: Path, repeats: List[int]) -> List[str]:
    lines = []
    for r in repeats:
        log = folder / f"proposals.{r}.log"
        if log.is_file():
            w = transcript_warning(read_transcript(log.read_text(encoding="utf-8", errors="replace")), CONSOLIDATE_TOOLS)
            if w:
                lines.append(f"- repeat {r}: {w}")
    return ["### Tool warnings", "", *lines, ""] if lines else []


def parts_lines(root: Path, arm: str) -> List[str]:
    """Parts written per repeat (skill 0.2.0), from each repeat's last manifest
    line; nothing for a skill before 0.2.0, which writes no parts."""
    last: Dict[int, Dict[str, Any]] = {}
    path = root / MANIFEST
    for raw in (path.read_text(encoding="utf-8").splitlines() if path.is_file() else []):
        try:
            e = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if e.get("arm") == arm and isinstance(e.get("repeat"), int):
            last[e["repeat"]] = e
    rows = {r: e for r, e in sorted(last.items())
            if e.get("parts_total") and e.get("parts_written") is not None and e.get("parts_taken") is not None
            and e.get("parts_taken") != [PROPOSALS] and e.get("parts_written") != [PROPOSALS]}
    if not rows:
        return []
    lines = ["### Parts written per repeat", "", "| Repeat | Outcome | Parts | Written | Compared | Not written |",
             "| --- | --- | --- | --- | --- | --- |"]
    for r, e in rows.items():
        written = list(e["parts_written"])
        missing = e.get("parts_total", 0) - len(written)
        lines.append(f"| {r} | {e.get('outcome')} | {e['parts_total']} | {len(written)} | "
                     f"{len(e['parts_taken']) if e.get('outcome') == OK else 0} | {missing} |")
    return lines + [""]


def arm_report(folder: Path, name: Callable[[str], str]) -> List[str]:
    repeats, bad = read_repeats(folder)
    lines = [f"## {folder.name}", ""] + parts_lines(folder.parent, folder.name)
    if not repeats:
        return lines + ["No readable proposals yet.", ""]
    n = len(repeats)
    lines += [f"Repeats compared: {n} ({', '.join(str(r) for r in repeats)})"
              + (f"; unreadable: {', '.join(f'{r} ({why})' for r, why in bad.items())}" if bad else ""), ""]
    made: Dict[Decision, Dict[int, Optional[str]]] = {}
    for r, entries in repeats.items():
        for d, conf in decisions(entries, name).items():
            made.setdefault(d, {})[r] = conf
    lines += ["### Agreement by pair", "",
              "| Verb | Pairs | Every repeat | At least two | One only | Share every | Share at least two |",
              "| --- | --- | --- | --- | --- | --- | --- |"]
    for v in VERBS:
        found = [len(by) for d, by in made.items() if d[0] == v]
        every, two = sum(c == n for c in found), sum(c >= 2 for c in found)
        lines.append(f"| {v} | {len(found)} | {every} | {two} | {sum(c == 1 for c in found)} | "
                     f"{_share(every, len(found))} | {_share(two, len(found))} |")
    lines += ["", "| Repeat | absorb entries | absorb pairs | broader pairs | relate pairs | high | medium | low |",
              "| --- |" + " --- |" * 7]
    for r, entries in repeats.items():
        by_verb = Counter(d[0] for d, by in made.items() if r in by)
        conf_counts = Counter(e.get("confidence") for e in entries)
        absorbs = sum("absorb_into" in e for e in entries)
        lines.append(f"| {r} | {absorbs} | " + " | ".join(str(by_verb[v]) for v in VERBS) + " | "
                     + " | ".join(str(conf_counts[c]) for c in RANK) + " |")
    by_pair: Dict[FrozenSet[str], Dict[str, Set[int]]] = defaultdict(lambda: defaultdict(set))
    for (v, pair), by in made.items():
        by_pair[frozenset(pair)][v] |= set(by)
    split = {p: vs for p, vs in by_pair.items() if len(vs) > 1}
    lines += ["", f"### Verb disagreements: {len(split)}", ""]
    for p in sorted(split, key=sorted):
        parts = []
        for d in sorted((d for d in made if frozenset(d[1]) == p), key=lambda d: VERBS.index(d[0])):
            parts.append(f"{show(d)} in {', '.join(str(r) for r in sorted(made[d]))}")
        lines.append(f"- {' / '.join(sorted(p))}: " + "; ".join(parts))
    differing = sorted((d for d, by in made.items() if len(by) < n and frozenset(d[1]) not in split),
                       key=lambda d: (VERBS.index(d[0]), d[1]))
    lines += ["", f"### Other pairs not found by every repeat: {len(differing)}", ""]
    for d in differing:
        by = made[d]
        lines.append(f"- {show(d)}: repeats {', '.join(str(r) for r in sorted(by))} "
                     f"({', '.join(str(by[r]) for r in sorted(by))})")
    return lines + [""] + _tool_lines(folder, list(repeats))


def write_report(root: Path) -> str:
    """The report over every arm folder holding proposals, written to <root>/consolidate_report.md."""
    arms = sorted(p for p in root.iterdir() if p.is_dir() and any(p.glob("proposals.*.yaml")))
    name, used = _namer(root)
    lines = [f"# Consolidate experiment {root.name}", "", used, ""]
    for folder in arms:
        lines += arm_report(folder, name)
    text = "\n".join(lines).rstrip() + "\n"
    (root / REPORT).write_text(text, encoding="utf-8")
    return text
