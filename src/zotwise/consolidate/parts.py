"""Reading a session's proposals in parts, so a session stopped partway still yields the parts it finished.

The parts are taken in parts.tsv order up to the first one missing or unparseable, which ends the list; the
entries of the taken parts are joined into one list and checked as one proposals file, so a later part may
name a survivor an earlier one absorbed. Code only: no model, no file written here.
"""

import re
from dataclasses import dataclass, field
from typing import Any, List, Optional, Sequence, Tuple

from .checks import ProposalsUnreadable, parse_proposals


@dataclass(frozen=True)
class TakenParts:
    entries: List[Any] = field(default_factory=list)   # every taken part's entries, in order
    taken: List[str] = field(default_factory=list)     # the part files taken, in order
    written: List[str] = field(default_factory=list)   # every part file present, in order
    total: int = 0                                     # the parts the session was asked for
    stop: Optional[str] = None                         # the first part not taken, when one is not
    stop_why: Optional[str] = None                     # "missing", or why it does not parse
    names: Tuple[str, ...] = ()                        # every part asked for, in order

    @property
    def not_taken(self) -> List[str]:
        return [n for n in self.names if n not in self.taken]


def take_parts(parts: Sequence[Tuple[str, str]], names: Sequence[str]) -> TakenParts:
    """`parts` the (file, text) pairs the session wrote, `names` every part it was asked for, in order."""
    texts = dict(parts)
    entries: List[Any] = []
    taken: List[str] = []
    stop = why = None
    for name in names:
        if name not in texts:
            stop, why = name, "missing"
            break
        try:
            rows = parse_proposals(texts[name])
        except ProposalsUnreadable as exc:
            stop, why = name, str(exc).replace("proposals.yaml", name, 1)
            break
        entries += rows
        taken.append(name)
    return TakenParts(entries, taken, [n for n in names if n in texts], len(names), stop, why, tuple(names))


def joined_text(parts: Sequence[Tuple[str, str]]) -> str:
    """The parts as written, each headed by a `# part-NN.yaml` comment, for the copy kept beside the
    transcript. Not parsed again: two flow-style parts joined need not parse as one file."""
    out = []
    for name, text in parts:
        out.append(f"# {name}\n" + (text if text.endswith("\n") else text + "\n"))
    return "".join(out)


def parts_summary(t: TakenParts, outcome: str) -> str:
    """`parts 4 of 10 applied; part 5 refused`. The first part not taken is named with
    why: missing or unparseable, or, when the session stopped there, the outcome (refused, usage_limit)."""
    head = f"parts {len(t.taken)} of {t.total} applied"
    if t.stop is None:
        return head
    # A missing part after a stop is where the session stopped; after a clean ending it was skipped.
    why = outcome.replace("_", " ") if t.stop_why == "missing" and outcome != "ok" else t.stop_why
    return f"{head}; {part_label(t.stop)} {why}"


def part_label(name: str) -> str:
    """`part-05.yaml` as `part 5`; any other file name as it is."""
    m = re.fullmatch(r"part-(\d+)\.yaml", name)
    return f"part {int(m.group(1))}" if m else name
