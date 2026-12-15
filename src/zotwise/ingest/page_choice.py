"""The page choice of the `mixed` input, made by code before the request or session: one
request cannot ask for more pages, so the figure and table pages are attached up front. Used by the API route's
`api-mixed` and by ingest's `mixed` (`extract_input`), whose session gets the same excerpt.

1. A page is chosen when a line of its text layer starts with a caption label (`Fig`, `Fig.`, `Figure`, `Table`,
   `Scheme`, any case) and then a number or a roman numeral. Each line is normalised as the checks
   normalise page text (`checks.pages.normalise`, glyph codes decoded first); line by line, since the rule is
   about where a line starts and the page-level normalisation joins the lines.
2. Captions cannot be found in an unreadable text layer. The checks' unreadable rule is per page (under
   `check_unreadable_min_chars` normalised characters, or over `check_unreadable_max_bad_share` bad characters); a
   paper counts as unreadable when more than half of its pages are (UNREADABLE_SHARE, a choice made here: the
   checks have no paper-level rule). Such a paper is left out, reason `unreadable`.
3. A paper whose chosen pages are more than 60% of it is left out, reason `over_60`: it would be the PDF route
   again.

The attached PDF holds only the chosen pages, written in memory with pypdf from the repaired bytes, so each page
keeps its image and text layer. Nothing is written to disk here.
"""

import io
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from pypdf import PdfReader, PdfWriter

from ..checks.pages import decode_glyphs, make_page, normalise

UNREADABLE, OVER_60 = "unreadable", "over_60"
MAX_SHARE = 0.60
UNREADABLE_SHARE = 0.5
# A label, then a number or a roman numeral from i to xxxix. Captions number far below 40, and only i, v and x are
# allowed, so a word like "mix", "did" or "civil" is never read as a number. A digit may follow the label directly
# ("Table1", as text layers often join them); a numeral needs whitespace (or the dot of "fig.") before it, or
# "Figureiv" would count.
_CAPTION = re.compile(r"^(?:(?:fig\.|fig|figure|table|scheme)\s*\d|(?:fig\.\s*|(?:fig|figure|table|scheme)\s+)"
                      r"(?:x{1,3}(?:ix|iv|v?i{0,3})|ix|iv|vi{0,3}|i{1,3})\b)")


@dataclass(frozen=True)
class PageChoice:
    """The pages chosen for one paper (1-based, in order), its page count, and why it is left out (or None)."""

    pages: Tuple[int, ...]
    total: int
    unreadable_pages: int
    left_out: Optional[str]

    @property
    def share(self) -> float:
        return len(self.pages) / self.total if self.total else 0.0

    def line(self) -> str:
        what = f"{len(self.pages)} of {self.total} pages ({self.share:.0%})"
        if self.unreadable_pages:
            what += f", {self.unreadable_pages} unreadable"
        return what + (f": left out ({self.left_out})" if self.left_out else f": pages {list(self.pages)}")


def has_caption(raw: str) -> bool:
    """A line of the page's text starting with a caption label and a number or roman numeral."""
    for line in (raw or "").splitlines():
        decoded, _ = decode_glyphs(line)
        if _CAPTION.match(normalise(decoded)):
            return True
    return False


def choose_pages(data: bytes, min_chars: Optional[int], max_bad_share: Optional[float]) -> PageChoice:
    """The rule above on the repaired PDF bytes.

    Raises:
        ValueError: pypdf cannot read the file.
    """
    try:
        reader = PdfReader(io.BytesIO(data))
        count = len(reader.pages)
    # A parser on arbitrary bytes can raise almost anything; the paper is then not choosable.
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"PDF could not be read: {type(exc).__name__}: {exc}") from None
    chosen: List[int] = []
    unreadable = 0
    for i in range(count):
        try:
            raw = reader.pages[i].extract_text() or ""
        except Exception:  # noqa: BLE001  (a page whose text fails reads as empty, so unreadable)
            raw = ""
        if make_page(i + 1, raw).unreadable(min_chars, max_bad_share):
            unreadable += 1
        if has_caption(raw):
            chosen.append(i + 1)
    left = None
    if count and unreadable / count > UNREADABLE_SHARE:
        left = UNREADABLE
    elif count and len(chosen) / count > MAX_SHARE:
        left = OVER_60
    return PageChoice(tuple(chosen), count, unreadable, left)


def subset_pdf(data: bytes, pages: Tuple[int, ...]) -> bytes:
    """A PDF of only these pages (1-based), in this order, each page copied whole."""
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter()
    for n in pages:
        writer.add_page(reader.pages[n - 1])
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
