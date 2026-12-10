"""Page text for the integrity checks.

The PDF is the one ingest reads: the item's single file attachment in Zotero storage, repaired in memory when
MIME-wrapped (`preflight.read_bytes`, the same rule ingest and ask use). Storage is only opened for reading.
Text comes from pypdf; normalisation is applied alike to quotes, titles and page text, so a match never
depends on how a PDF encoded a ligature or broke a line.
"""

import io
import logging
import re
import unicodedata
from dataclasses import dataclass
from functools import cached_property
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from pypdf import PdfReader

from ..preflight import PreflightError, read_bytes, sha256
from .columns import page_columns

logger = logging.getLogger(__name__)

# NFKC already folds the Unicode ligature code points; these are listed too so the rule does not depend on it.
LIGATURES = {"ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl", "ﬅ": "st",
             "ﬆ": "st", "æ": "ae", "œ": "oe"}
SOFT_HYPHEN = "­"
# A hyphen (ASCII or Unicode hyphen) at a line end, then the line break: the word goes on on the next line.
_LINE_END_HYPHEN = re.compile(r"[-‐‑]\s*\n\s*")
_SPACE = re.compile(r"\s+")
REPLACEMENT = "�"
# pypdf writes a glyph it could not map to Unicode as its glyph name with a slash: `/c98`, `/h11005`. Other names are
# not taken after a letter, so a unit such as `m/s2` stays text; a run of codes (`/c98/c101`) follows a digit, which
# is allowed. `/c` and digits is always a glyph code, even after a letter (`mol/c01`): no unit is `c`
# and a number.
_GLYPH = re.compile(r"/(c)(\d+)|(?<![A-Za-z])/([A-Za-z]+)(\d+)")
# Wiley's symbol font: the glyph name `/C0` is the minus sign wherever it stands, even after a letter
# (`mol m/C03` is `mol m−3`), and a `¼` with whitespace on both sides is `=` (`p1 ¼ 32.3`). Neither string
# occurs otherwise; `¼` inside a word or beside a digit (`1¼`) is left as it is.
WILEY_MINUS = "/C0"
_WILEY_EQUALS = re.compile(r"(?<=\s)\u00bc(?=\s)")


def normalise(text: str) -> str:
    """NFKC, ligatures to letters, soft hyphens removed, a line-end hyphen joined to
    the next word, whitespace to one space, case folded. Idempotent, so normalised text can be passed again."""
    text = "".join(LIGATURES.get(ch, ch) for ch in text or "")
    text = unicodedata.normalize("NFKC", text).replace(SOFT_HYPHEN, "")
    # The join must come before whitespace is collapsed, while the line break still marks the line end.
    text = _LINE_END_HYPHEN.sub("", text)
    return _SPACE.sub(" ", text).strip().casefold()


def _bad(ch: str) -> bool:
    """U+FFFD or a private-use character: what a broken text layer leaves behind."""
    return ch == REPLACEMENT or unicodedata.category(ch) == "Co"


@dataclass(frozen=True)
class Page:
    """One PDF page: its number (1-based), normalised text, and the stats of the unreadable rule.

    `columns` is the column-order reading of a two-column page (`columns.column_text`), decoded
    and normalised like `text`; None when the page is not two columns. Only the quote check reads it: the title
    check, the DOI search, the unreadable rule and the bad-character share keep the as-written text."""

    number: int
    text: str
    length: int
    bad_share: float
    columns: Optional[str] = None

    def unreadable(self, min_chars: Optional[int], max_bad_share: Optional[float]) -> bool:
        """Unreadable to code by length and glyph share. False while the rule is not calibrated:
        nothing is called unreadable on a guessed cut-off."""
        if min_chars is None or max_bad_share is None:
            return False
        return self.length < min_chars or self.bad_share > max_bad_share


def decode_glyphs(raw: str) -> tuple:
    """`/cNN` with NN a printable ASCII code (32 to 126) is that character; `/C0` is the minus sign
    and the characters after it stay; any other glyph name becomes a space. Returns the text and the number of glyph names that could not be decoded."""
    undecoded = 0

    def _one(m: "re.Match[str]") -> str:
        nonlocal undecoded
        name, digits = (m.group(1), m.group(2)) if m.group(1) else (m.group(3), m.group(4))
        code = int(digits)
        if name == "c" and 32 <= code <= 126:
            return chr(code)
        undecoded += 1
        return " "

    # `/C0` first: the general rule would take `/C03` for a glyph name and drop the 3.
    return _GLYPH.sub(_one, raw.replace(WILEY_MINUS, "\u2212")), undecoded


def _page_text(raw: str) -> tuple:
    # Glyph codes are decoded on the raw text, before case folding, since `/c66` is `B` and `/c98` is `b`.
    decoded, undecoded = decode_glyphs(raw or "")
    # Before NFKC, which would turn the `\u00bc` into `1\u20444` and so add false numbers.
    return normalise(_WILEY_EQUALS.sub("=", decoded)), undecoded


def make_page(number: int, raw: str, columns_raw: Optional[str] = None) -> Page:
    text, undecoded = _page_text(raw)
    # An undecoded glyph left a space, which normalising may fold away, so it is counted beside the bad characters.
    bad = sum(1 for ch in text if _bad(ch)) + undecoded
    share = min(1.0, round(bad / len(text), 4)) if text else 0.0
    columns = _page_text(columns_raw)[0] if columns_raw is not None else None
    return Page(number=number, text=text, length=len(text), bad_share=share, columns=columns or None)


@dataclass(frozen=True)
class PdfText:
    """A whole PDF as the checks see it. `sha256_read` is the hash of the bytes read (repaired when wrapped)."""

    sha256_read: str
    pages: List[Page]

    def page(self, number: int) -> Optional[Page]:
        return self.pages[number - 1] if 1 <= number <= len(self.pages) else None

    def joined(self, numbers: Sequence[int], columns: bool = False) -> str:
        """Normalised text of these pages in order, one space between, for a quote over a page break. With
        `columns`, a two-column page gives its column reading; a page without one gives its text as written."""
        return " ".join((p.columns or p.text) if columns else p.text
                        for n in numbers if (p := self.page(n)) is not None)

    def has_columns(self, numbers: Sequence[int]) -> bool:
        """Some page of these has a column reading, so `joined(..., columns=True)` differs."""
        return any(p.columns for n in numbers if (p := self.page(n)) is not None)

    @cached_property
    def all_text(self) -> str:
        return " ".join(p.text for p in self.pages)

    @cached_property
    def all_numbers(self) -> frozenset:
        """Every number in the PDF text in either number reading (match.number_set), of the as-written and
        the column page readings, for the parameter check."""
        # Imported here: match imports this module for normalise.
        from .match import number_set
        return number_set(self.all_text) | number_set(" ".join(p.columns for p in self.pages if p.columns))


class PdfUnavailable(Exception):
    """No single readable PDF for the item: missing, several, unrepairable or not parseable."""


def pdf_path(item: Dict[str, Any]) -> Optional[str]:
    """The path of the one file PDF ingest would read, or None (none, or more than one: ingest reads none)."""
    # Imported here: the ingest package imports the attachment gate, which imports this module.
    from ..ingest.queue import file_pdfs
    pdfs = [a for a in file_pdfs(item) if a.get("path")]
    return pdfs[0]["path"] if len(pdfs) == 1 else None


def pdf_bytes(path: str) -> bytes:
    """The bytes a session would read from this Zotero file, the file opened read-only.

    Raises:
        PdfUnavailable: The file cannot be read or its MIME wrapper cannot be repaired.
    """
    try:
        with Path(path).open("rb") as fh:          # read-only handle; storage is never written
            data = fh.read()
    except OSError as exc:
        raise PdfUnavailable(f"PDF missing or unreadable: {type(exc).__name__}") from None
    try:
        return read_bytes(data)
    except PreflightError as exc:
        raise PdfUnavailable(f"PDF could not be repaired: {exc}") from None


def read_text(data: bytes, max_pages: Optional[int] = None) -> PdfText:
    """Page text with pypdf. A page whose text cannot be extracted reads as empty (and so unreadable).

    Raises:
        PdfUnavailable: pypdf cannot open the file at all.
    """
    try:
        reader = PdfReader(io.BytesIO(data))
        count = len(reader.pages)
    # A parser on arbitrary bytes can raise almost anything; the paper is then not checkable.
    except Exception as exc:  # noqa: BLE001
        raise PdfUnavailable(f"PDF could not be read: {type(exc).__name__}: {exc}") from None
    pages = []
    for i in range(count if max_pages is None else min(count, max_pages)):
        try:
            raw = reader.pages[i].extract_text() or ""
        except Exception as exc:  # noqa: BLE001
            logger.debug("page %d text failed: %s: %s", i + 1, type(exc).__name__, exc)
            raw = ""
        # After the as-written text: the column reading rewrites the page's content stream in memory.
        columns = page_columns(reader.pages[i]) if raw.strip() else None
        pages.append(make_page(i + 1, raw, columns))
    return PdfText(sha256_read=sha256(data), pages=pages)


def item_text(item: Dict[str, Any], max_pages: Optional[int] = None) -> PdfText:
    """The item's PDF as the checks see it.

    Raises:
        PdfUnavailable: No single file PDF, or it cannot be read.
    """
    path = pdf_path(item)
    if path is None:
        raise PdfUnavailable("no single PDF file attachment")
    return read_text(pdf_bytes(path), max_pages)
