"""Absorb groups and the experiment vocabulary.

An `absorb` entry is read as a group: its `absorb` names plus its `absorb_into`, which is the surviving name
(the session's choice: picking it in code by paper count chose worse names, such as abbreviations over their
expansions). The experiment report compares repeats by pairs within a group, so direction does not matter there.
"""

from pathlib import Path
from typing import Any, Dict, List


def group_of(entry: Dict[str, Any]) -> List[str]:
    """The members of an absorb entry, the session's target first, each once."""
    return list(dict.fromkeys([entry["absorb_into"], *entry["absorb"]]))


def vocabulary_tsv(path: Path) -> List[Dict[str, Any]]:
    """The vocabulary.tsv an experiment's sessions read, back as entries (canonical, aliases, papers)."""
    rows = path.read_text(encoding="utf-8").splitlines()[1:]
    entries = []
    for row in rows:
        cells = row.split("\t")
        if len(cells) < 4 or not cells[0]:
            continue
        aliases = [a for a in cells[1].split("; ") if a]
        entries.append({"canonical": cells[0], "aliases": aliases, "papers": int(cells[3]) if cells[3].isdigit() else 0})
    return entries
