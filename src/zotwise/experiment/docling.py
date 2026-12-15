"""The docling Markdown of an item, the input of the `md` and `mixed` experiment modes.

The Markdown is found in the Zotero snapshot: the item's one `text/markdown` file attachment whose YAML
frontmatter carries `zotero_key: "<the item key>"`. That frontmatter is the docling signature: a Markdown
attachment without it (a leftover web-plugin `.md`) is never used. Storage is only opened for reading.

Also here: the token estimate a dry run prints, stated in its output as fixed figures, and
the page-marker count of the docling page-marker hook (`docling_page_marker`).
"""

import io
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional

from pypdf import PdfReader

from ..zotero.files import FILE_MODES

logger = logging.getLogger(__name__)

MARKDOWN_TYPE = "text/markdown"
NO_MARKDOWN = "no docling Markdown in Zotero"
_KEY = re.compile(r"""^zotero_key:\s*["']?([A-Za-z0-9]+)["']?\s*$""", re.M)
# The dry run's estimate. A PDF page sent as text plus image is priced at a fixed figure; a
# Markdown file at its characters over 4. Both are stated in the output, never presented as counts.
TOKENS_PER_PDF_PAGE = 2500
CHARS_PER_TOKEN = 4


@dataclass(frozen=True)
class Markdown:
    """One item's docling Markdown: where it is, its size, and how many page markers it carries."""

    path: str
    size: int
    chars: int
    markers: Optional[int]      # None when `docling_page_marker` is not set

    @property
    def name(self) -> str:
        return Path(self.path).name

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.chars)


def estimate_tokens(chars: int) -> int:
    return -(-chars // CHARS_PER_TOKEN)


def frontmatter_key(text: str) -> Optional[str]:
    """The `zotero_key` of a YAML frontmatter block at the very start of the text, or None."""
    if not text.startswith("---"):
        return None
    end = text.find("\n---", 3)
    if end < 0:
        return None
    m = _KEY.search(text[3:end])
    return m.group(1) if m else None


def usable_marker(marker: str) -> str:
    """The configured page-marker pattern, or "" (no markers counted) with a warning when it does not compile:
    a typo in config.toml costs the marker count, not the plan or the run."""
    if not marker:
        return ""
    try:
        re.compile(marker)
    except re.error as exc:
        logger.warning("docling_page_marker is not a valid pattern (%s); going on without page markers", exc)
        return ""
    return marker


def find_markdown(item: Dict[str, Any], marker: str = "") -> Optional[Markdown]:
    """The item's one docling Markdown on disk, or None when it has none, several, or the file is unreadable.
    `marker` is the configured page-marker regex; its matches are counted when it is set."""
    found = []
    for att in item.get("attachments") or []:
        if att.get("content_type") != MARKDOWN_TYPE or att.get("link_mode") not in FILE_MODES or not att.get("path"):
            continue
        try:
            text = Path(att["path"]).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if frontmatter_key(text) == item.get("item_key"):
            found.append((att["path"], text))
    if len(found) != 1:
        return None
    path, text = found[0]
    markers = len(re.findall(marker, text)) if marker else None
    return Markdown(path=path, size=len(text.encode("utf-8")), chars=len(text), markers=markers)


def page_count(pdf_path: Optional[str]) -> Optional[int]:
    """Pages of the PDF a session would read (repaired in memory when MIME-wrapped, storage opened read-only),
    or None when it cannot be read or counted."""
    # Imported here: checks.pages imports pypdf and the column reader, needed only for a plan.
    from ..checks.pages import PdfUnavailable, pdf_bytes
    if not pdf_path:
        return None
    try:
        data = pdf_bytes(pdf_path)
        n = len(PdfReader(io.BytesIO(data)).pages)
    except PdfUnavailable:
        return None
    # A parser on arbitrary bytes can raise almost anything; any failure here only means "not counted".
    except Exception:  # noqa: BLE001
        return None
    return n or None
