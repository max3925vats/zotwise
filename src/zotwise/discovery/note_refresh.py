"""Rewriting a weekly note in place (`discovery note` on a day that already has one) without losing what the reader
did to it.

The new text is built as for a new note. Then, from the old text:
- a paper line that is ticked or carries a mark (adds/ticks.py) replaces the new line of the same paper, so a tick
  waiting for the next run, or the record of one handled, stays;
- a paper the new text no longer lists (added to the library since, moved to Added to library) keeps its old
  lines, at the end of its old section, or in its old section recreated before the footer.
Paper lines are found by their `<!-- cand_id: N -->` tag; a paper's block is its line and the indented lines under
it. Lines without a tag (headings, hints, the footer) come from the new text.
"""

import re
from typing import Dict, List, Optional, Tuple

from .adds.ticks import ADDED_MARK, ALREADY_MARK, NO_IDENTIFIER_MARK
from .note import FOOTERS

_CAND = re.compile(r"<!-- cand_id: (\d+) -->")
_TICKED = re.compile(r"^(?:> )?- \[[xX]\] ")


def _cand(line: str) -> Optional[int]:
    m = _CAND.search(line)
    return int(m.group(1)) if m else None


def _kept(line: str) -> bool:
    """A line the reader ticked, or one a run marked once handled."""
    return bool(_TICKED.match(line)) or any(m in line for m in (ADDED_MARK, ALREADY_MARK, NO_IDENTIFIER_MARK))


def _blocks(lines: List[str]) -> List[Tuple[str, int, List[str]]]:
    """(section heading, cand_id, the paper's lines) for every tagged paper line, in note order."""
    out: List[Tuple[str, int, List[str]]] = []
    section = ""
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            section = line
        cid = _cand(line)
        if cid is None:
            i += 1
            continue
        block = [line]
        prefix = "> " if line.startswith("> ") else ""
        i += 1
        while i < len(lines) and lines[i].startswith(prefix + "  ") and _cand(lines[i]) is None:
            block.append(lines[i])
            i += 1
        out.append((section, cid, block))
    return out


def _section_end(lines: List[str], heading: str) -> Optional[int]:
    """The index after the last non-blank line of `heading`'s section, or None when the new text lacks it."""
    if heading not in lines:
        return None
    start = lines.index(heading)
    end = next((j for j in range(start + 1, len(lines)) if lines[j].startswith("## ")), len(lines))
    while end > start + 1 and not lines[end - 1].strip():
        end -= 1
    return end


def merged(old: str, new: str) -> str:
    """The new note text with the old note's ticked, marked and no longer listed papers kept."""
    lines = new.split("\n")
    listed = {cid: i for i, line in enumerate(lines) if (cid := _cand(line)) is not None}
    leftover: Dict[str, List[str]] = {}
    for section, cid, block in _blocks(old.split("\n")):
        if cid in listed:
            if _kept(block[0]):
                i = listed[cid]
                prefix = "> " if lines[i].startswith("> ") else ""
                lines[i] = prefix + block[0].removeprefix("> ")
            continue
        leftover.setdefault(section, []).extend(block)
    for heading, block in leftover.items():
        end = _section_end(lines, heading)
        if end is None:
            at = next((i for i, line in enumerate(lines) if line in FOOTERS), len(lines))
            lines[at:at] = [heading, "", *block, ""]
            continue
        start = lines.index(heading)
        lines[end:end] = block
        if "None this week" in lines[start:end]:
            lines.pop(start + lines[start:end].index("None this week"))
    return "\n".join(lines)


__all__ = ["merged"]
