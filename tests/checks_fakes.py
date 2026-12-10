"""Fixtures for the integrity checks: real PDFs with a text layer, written with pypdf.

Each page is a list of lines drawn in Helvetica, so pypdf's own text extraction reads them back with the
line breaks, which is what the normalisation and matching tests need.
"""

import io
from typing import List, Sequence, Union

from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DecodedStreamObject, DictionaryObject, NameObject, NumberObject

Page = Union[str, Sequence[str]]


def _escape(line: str) -> str:
    return line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def text_pdf(pages: Sequence[Page]) -> bytes:
    """A PDF with one page per entry; an entry is a string (lines split on newlines) or a list of lines.
    An empty entry is a page with no text layer."""
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica"),
                             NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
    font_ref = writer._add_object(font)
    for entry in pages:
        lines: List[str] = entry.split("\n") if isinstance(entry, str) else list(entry)
        page = writer.add_blank_page(width=612, height=792)
        body = "BT /F1 10 Tf 12 TL 40 750 Td " + " ".join(f"({_escape(x)}) Tj T*" for x in lines if x) + " ET"
        stream = DecodedStreamObject()
        stream.set_data(body.encode("latin-1"))
        page[NameObject("/Contents")] = writer._add_object(stream)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
            NameObject("/ProcSet"): ArrayObject([NameObject("/PDF"), NameObject("/Text")])})
        page[NameObject("/Rotate")] = NumberObject(0)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def mime_wrap(pdf: bytes, boundary: bytes = b"----WebKitFormBoundaryX") -> bytes:
    """The known multipart form-data wrapper around a PDF (preflight.plan_repair cuts it)."""
    head = (b"--" + boundary + b"\r\nContent-Disposition: form-data; name=\"file\"; filename=\"a.pdf\"\r\n"
            b"Content-Type: application/pdf\r\n\r\n")
    return head + pdf + b"\r\n--" + boundary + b"--\r\n"


def two_column_pdf(left: Sequence[str], right: Sequence[str], title: str = "", tj_gap: bool = False) -> bytes:
    """One page of two columns drawn baseline by baseline across both, as older Elsevier PDFs do: each baseline
    shows its left line, then its right line on the same y. With `tj_gap` the two are one `TJ` array whose large
    negative offset is the column gap; otherwise the right line is placed with `Tm`. `title` is a full-width line
    above both columns."""
    writer = PdfWriter()
    font = DictionaryObject({NameObject("/Type"): NameObject("/Font"), NameObject("/Subtype"): NameObject("/Type1"),
                             NameObject("/BaseFont"): NameObject("/Helvetica"),
                             NameObject("/Encoding"): NameObject("/WinAnsiEncoding")})
    font_ref = writer._add_object(font)
    page = writer.add_blank_page(width=612, height=792)
    ops = ["BT /F1 10 Tf"]
    if title:
        ops.append(f"1 0 0 1 60 760 Tm ({_escape(title)}) Tj")
    for i in range(max(len(left), len(right))):
        y = 720 - 12 * i
        a = _escape(left[i]) if i < len(left) else ""
        b = _escape(right[i]) if i < len(right) else ""
        if tj_gap:
            # 30 em at 10 pt: the right line starts well right of the middle whatever the left line's width.
            ops.append(f"1 0 0 1 50 {y} Tm [({a}) -30000 ({b})] TJ")
        else:
            ops.append(f"1 0 0 1 50 {y} Tm ({a}) Tj 1 0 0 1 320 {y} Tm ({b}) Tj")
    ops.append("ET")
    stream = DecodedStreamObject()
    stream.set_data(" ".join(ops).encode("latin-1"))
    page[NameObject("/Contents")] = writer._add_object(stream)
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): font_ref}),
        NameObject("/ProcSet"): ArrayObject([NameObject("/PDF"), NameObject("/Text")])})
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
