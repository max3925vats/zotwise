"""Pages read: the session's Read calls on the paper's
PDF must cover pages 1 to `pages`; a gap fails the paper with reason `pages not read: N, M`.

A Read call names its pages as `pages` ranges ("1-20", "21-24", "3", or a comma list); one without `pages`
reads the whole file: the Read tool refuses that for a long PDF, and a refused call (an error result) covers
nothing, so a whole-file read that succeeded covered every page. Skipped when `pages` was not counted.
"""

import re
from pathlib import PurePath
from typing import Iterable, List, Optional, Set

from .transcript import Transcript

_RANGE = re.compile(r"^\s*(\d+)\s*(?:[-\u2013]\s*(\d+)\s*)?$")


def parse_pages(spec: str, total: int) -> Set[int]:
    """The pages one `pages` argument names, within 1..total; an unparseable part names none."""
    out: Set[int] = set()
    for part in spec.split(","):
        m = _RANGE.match(part)
        if m is None:
            continue
        first, last = int(m.group(1)), int(m.group(2) or m.group(1))
        out.update(range(max(first, 1), min(last, total) + 1))
    return out


def covered(t: Transcript, pdf_name: str, total: int) -> Set[int]:
    """Pages of the PDF named `pdf_name` (its file name, as the session's path may be relative) that the
    session's successful Read calls covered."""
    pages: Set[int] = set()
    for tool_id, (path, spec) in t.reads.items():
        if tool_id in t.failed_tool_ids or PurePath(path).name != pdf_name:
            continue
        pages |= parse_pages(spec, total) if spec is not None else set(range(1, total + 1))
    return pages


def ranges(pages: Iterable[int]) -> str:
    """`5-9, 12` for the reason line."""
    nums = sorted(set(pages))
    parts: List[str] = []
    i = 0
    while i < len(nums):
        j = i
        while j + 1 < len(nums) and nums[j + 1] == nums[j] + 1:
            j += 1
        parts.append(str(nums[i]) if i == j else f"{nums[i]}-{nums[j]}")
        i = j + 1
    return ", ".join(parts)


def gap_reason(t: Transcript, pdf_name: str, total: Optional[int]) -> Optional[str]:
    """`pages not read: N, M` when a page of 1..total was not read; None when all were, or `pages` is unknown."""
    if not total:
        return None
    missing = set(range(1, total + 1)) - covered(t, pdf_name, total)
    return f"pages not read: {ranges(missing)}" if missing else None
