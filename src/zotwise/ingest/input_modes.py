"""Input modes: what an extraction session reads (the PDF, the docling Markdown, or both).

`pdf` is ingest's own path, unchanged. `md` gives the session the item's docling Markdown and not the PDF;
`mixed` gives both. The PDF is still copied and repaired first in every mode, because the invocation passes its
`pdf_sha256` and `pages` (the record's provenance stays the PDF); in `md` it is then deleted from the temp
folder before the session starts, so the session has no PDF to open.

Coverage per mode (the pages-read rule, extended): `pdf` as for ingest; `md` and `mixed`, the session's
successful Read calls on the Markdown must cover every line of it. In `mixed` the PDF pages are free, and the
pages read are recorded (`pdf_pages_read`). A Read call covers `limit` lines from `offset`; the Read tool's
defaults are line 1 and 2000 lines. A call whose result was an error (a file too large to read whole) covers
nothing, as for the PDF.
"""

import hashlib
import shutil
from pathlib import Path, PurePath
from typing import List, Optional, Set, Tuple, Union

from .pages_read import covered, gap_reason, ranges
from .transcript import Transcript

PDF, MD, MIXED = "pdf", "md", "mixed"
INPUT_MODES = (PDF, MD, MIXED)
READ_DEFAULT_LIMIT = 2000      # lines the Read tool returns when no limit is given
# The lab's Markdown drafts copy paper-extract 0.6.1's output schema unchanged but carry
# their own version line (0.1.0). Ingest writes this as `source.schema_version`, so the renderer's version rules
# read the schema the record actually has, not the draft's own number.
MD_SKILLS_SCHEMA = "0.6.1"


def line_count(text: str) -> int:
    """Lines as the Read tool numbers them: one per line break, a last line without one included."""
    return len(text.splitlines())


def copy_markdown(source: Optional[str], tmp: Path, key: str) -> Union[Tuple[Path, str, int], str]:
    """Copy the Zotero Markdown (opened read-only, never written) to <tmp>/<key>.md. Returns (copy, sha256 of
    its bytes, line count), or the skip reason when there is none or it cannot be read."""
    dest = tmp / f"{key}.md"
    try:
        if not source:
            raise FileNotFoundError("no docling Markdown")
        shutil.copyfile(source, dest)
        data = dest.read_bytes()
    except OSError as exc:
        return f"Markdown missing or unreadable at copy: {type(exc).__name__}: {exc}"
    return dest, hashlib.sha256(data).hexdigest(), line_count(data.decode("utf-8", errors="replace"))


def lines_covered(t: Transcript, md_name: str, total: int) -> Set[int]:
    """Lines 1..total of the Markdown named `md_name` (its file name) that successful Read calls covered."""
    lines: Set[int] = set()
    for tool_id, (path, _) in t.reads.items():
        if tool_id in t.failed_tool_ids or PurePath(path).name != md_name:
            continue
        offset, limit = t.read_lines.get(tool_id, (None, None))
        first = max(offset or 1, 1)
        last = first + (limit if limit and limit > 0 else READ_DEFAULT_LIMIT) - 1
        lines.update(range(first, min(last, total) + 1))
    return lines


def md_gap_reason(t: Transcript, md_name: str, total: Optional[int]) -> Optional[str]:
    """`Markdown lines not read: N-M` when a line of 1..total was not read; None when all were."""
    if not total:
        return None
    missing = set(range(1, total + 1)) - lines_covered(t, md_name, total)
    return f"Markdown lines not read: {ranges(missing)}" if missing else None


def coverage_gap(t: Transcript, key: str, mode: str, pages: Optional[int], md_lines: Optional[int]) -> Optional[str]:
    """The per-mode coverage rule: the PDF's pages for `pdf`, the Markdown's lines otherwise."""
    if mode == PDF:
        return gap_reason(t, f"{key}.pdf", pages)
    return md_gap_reason(t, f"{key}.md", md_lines)


def pages_read(t: Transcript, key: str, pages: Optional[int]) -> List[int]:
    """The PDF pages a `mixed` session read, sorted; empty when the page count is unknown."""
    return sorted(covered(t, f"{key}.pdf", pages)) if pages else []
