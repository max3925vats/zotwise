"""Ticked papers in the weekly Discovery notes, added to Zotero through its local API."""

from .command import AddResult, add_counts, add_ticked, pdf_lines, waiting_for_pdf

__all__ = ["AddResult", "add_counts", "add_ticked", "pdf_lines", "waiting_for_pdf"]
