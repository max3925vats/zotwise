"""The size of a skill's Batch API request counts the pages of every PDF it carries, so the expected cost, the cap
check and the too-large check see the PDFs too. A PDF whose pages cannot be counted is left out and named."""

import io
import logging

from pypdf import PdfWriter

from zotwise import skill_api
from zotwise.skill_api import PDF_PAGE_TOKENS, content_blocks, size


def _pdf(pages: int) -> bytes:
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


SYSTEM = [{"type": "text", "text": "system"}]


def test_every_pdf_block_adds_its_pages(tmp_path):
    (tmp_path / "a.pdf").write_bytes(_pdf(3))
    (tmp_path / "b.pdf").write_bytes(_pdf(2))
    with_pdfs = size(SYSTEM, content_blocks(tmp_path, "go"))
    (tmp_path / "a.pdf").unlink()
    (tmp_path / "b.pdf").unlink()
    without = size(SYSTEM, content_blocks(tmp_path, "go"))
    assert with_pdfs.input_tokens - without.input_tokens >= 5 * PDF_PAGE_TOKENS
    assert with_pdfs.uncounted == ()


def test_a_given_page_count_is_used_as_it_is(tmp_path):
    (tmp_path / "a.pdf").write_bytes(_pdf(3))
    content = content_blocks(tmp_path, "go")
    assert size(SYSTEM, content, pdf_pages=10).input_tokens - size(SYSTEM, content, pdf_pages=0).input_tokens \
        == 10 * PDF_PAGE_TOKENS


def test_many_pages_make_the_request_too_large(tmp_path, monkeypatch):
    monkeypatch.setattr(skill_api, "CONTEXT_TOKENS", 100_000)
    (tmp_path / "a.pdf").write_bytes(_pdf(40))
    assert size(SYSTEM, content_blocks(tmp_path, "go")).too_large() is not None


def test_an_uncountable_pdf_is_left_out_and_named(tmp_path, caplog):
    (tmp_path / "good.pdf").write_bytes(_pdf(2))
    (tmp_path / "broken.pdf").write_bytes(b"not a pdf at all")
    with caplog.at_level(logging.WARNING):
        sz = size(SYSTEM, content_blocks(tmp_path, "go"))
    assert sz.uncounted == ("inputs/broken.pdf",)
    assert "inputs/broken.pdf" in caplog.text
    assert sz.input_tokens >= 2 * PDF_PAGE_TOKENS
