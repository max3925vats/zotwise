"""`pdf_pages(item_key, pages)`: page text from an extracted paper's Zotero PDF.

As ingest does: the Zotero file is copied to a temp folder, a MIME-wrapped
copy is repaired there, and only the copy is read. Zotero storage is opened read-only by the copy and
by nothing else.
"""

import re
import shutil
import tempfile
from pathlib import Path
from typing import Any, Dict, List

from pypdf import PdfReader

from ..config import Config
from ..ingest.queue import file_pdfs
from ..preflight import PreflightError, read_bytes
from . import parts
from .common import Refusal, item_key, snapshot
from .unextracted import INGEST_COMMAND, extracted_keys

MAX_PAGES = 5
_RANGE = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+)\s*)?$")


def parse_pages(spec: str) -> List[int]:
    """'7', '3-5' or '1, 4, 9-10' as 1-based page numbers in the order given, at most MAX_PAGES."""
    pages: List[int] = []
    for part in str(spec or "").split(","):
        m = _RANGE.match(part)
        if m is None:
            raise Refusal(f"pages {spec!r}: use page numbers and ranges such as '7', '3-5' or '1, 4'")
        first, last = int(m.group(1)), int(m.group(2) or m.group(1))
        if first < 1 or last < first:
            raise Refusal(f"pages {spec!r}: pages start at 1 and a range runs upward")
        if last - first >= MAX_PAGES:
            raise Refusal(f"at most {MAX_PAGES} pages per call")
        pages += [p for p in range(first, last + 1) if p not in pages]
        if len(pages) > MAX_PAGES:
            raise Refusal(f"at most {MAX_PAGES} pages per call")
    return pages


def _source(cfg: Config, key: str) -> str:
    item = snapshot(cfg).get(key)
    if item is None:
        raise Refusal(f"{key} is not in the Zotero snapshot")
    # Reading a paper is ingest's job, so an unextracted paper's PDF is never opened.
    if key not in extracted_keys(cfg.state_path):
        raise Refusal(f"{key} is not extracted, and ask never reads the PDF of an unextracted paper: name it with "
                      f"unextracted(text) as not yet read, and give the command to extract it: "
                      f"`{INGEST_COMMAND} {key}` (ingest)")
    pdfs = [a for a in file_pdfs(item) if a.get("path")]
    if not pdfs:
        raise Refusal(f"{key} has no PDF file in Zotero")
    if len(pdfs) > 1:
        raise Refusal(f"{key} has {len(pdfs)} PDFs ({', '.join(a['attachment_key'] for a in pdfs)}); "
                      "ingest reads none of them")
    return pdfs[0]["path"]


def _copy(source: str, tmp: Path, key: str) -> Path:
    """The temp copy, repaired when MIME-wrapped; the Zotero file itself is only read."""
    pdf = tmp / f"{key}.pdf"
    try:
        shutil.copyfile(source, pdf)
    except OSError as exc:
        raise Refusal(f"{key}: PDF missing or unreadable: {type(exc).__name__}") from None
    data = pdf.read_bytes()
    try:
        repaired = read_bytes(data)
    except PreflightError as exc:
        raise Refusal(f"{key}: PDF could not be repaired: {exc}") from None
    if repaired is not data:
        pdf.write_bytes(repaired)
    return pdf


def pdf_pages(cfg: Config, key: str, pages: str) -> Dict[str, Any]:
    key = item_key(key)
    wanted = parse_pages(pages)
    source = _source(cfg, key)
    with tempfile.TemporaryDirectory(prefix="zotwise-ask-") as tmp:
        pdf = _copy(source, Path(tmp), key)
        try:
            reader = PdfReader(pdf)
            total = len(reader.pages)
            out = [{"page": p, "text": reader.pages[p - 1].extract_text() or ""} for p in wanted if p <= total]
        # A parser on arbitrary bytes can raise almost anything; the answer then says it could not read it.
        except Exception as exc:  # noqa: BLE001
            raise Refusal(f"{key}: PDF could not be read: {type(exc).__name__}: {exc}") from None
    beyond = [p for p in wanted if p > total]
    return {"item_key": key, "page_count": total, "pages": out,
            "note": f"the PDF has {total} pages; not there: {', '.join(map(str, beyond))}" if beyond else None,
            "cite_as": "(Surname Year, p. N), N the PDF page number given here"}


def pdf_text(cfg: Config, key: str, pages: str, part: int = 1) -> str:
    """`pdf_pages` as Markdown in parts, as `paper` and `concept` come: a few dense pages, or a page whose text
    layer pypdf reads twice, can pass the client's size limit for one tool result. The location lines come with
    part 1; each page is headed with its PDF page number so a later part still says which page it is."""
    result = pdf_pages(cfg, key, pages)
    head = [f"item_key: {result['item_key']}", f"page_count: {result['page_count']}"]
    if result.get("note"):
        head.append(f"note: {result['note']}")
    head.append(f"cite_as: {result['cite_as']}")
    body = "".join(f"## PDF page {p['page']}\n\n{p['text'].rstrip()}\n\n" for p in result["pages"])
    # parse_pages has let only digits, commas, dashes and spaces through, so the spec quotes safely.
    return parts.paged(body, part, "\n".join(head) + "\n\n",
                       f'pdf_pages("{result["item_key"]}", "{pages.strip()}", part={{n}})')
