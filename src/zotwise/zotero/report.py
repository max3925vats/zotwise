"""Summary figures over inventory.json, and the printed text."""

from collections import Counter, defaultdict
from typing import Any, Dict, List

from ..console import examples
from .files import FILE_MODES


def summarize(inv: Dict[str, Any]) -> Dict[str, Any]:
    items = inv["items"]
    atts = [(i, a) for i in items for a in i["attachments"]]
    # A "PDF attachment" here is a PDF with a file behind it; linked_url PDFs are only web links.
    pdf_counts = Counter(sum(1 for a in i["attachments"] if a["is_pdf"] and a["link_mode"] in FILE_MODES)
                         for i in items)
    pdfs = [(i, a) for i, a in atts if a["is_pdf"] and a["link_mode"] in FILE_MODES]
    wrapped = {a["attachment_key"] for _, a in pdfs if a["mime_wrapped"]}

    sha_items: Dict[str, set] = defaultdict(set)
    for i, a in atts:
        if a["sha256"]:
            sha_items[a["sha256"]].add(i["item_key"])
    doi_items: Dict[str, List[str]] = defaultdict(list)
    for i in items:
        if i["doi"]:
            doi_items[i["doi"]].append(i["item_key"])

    return {
        "library_version": inv["library_version"],
        "library_versions_seen": inv["library_versions_seen"],
        "items": len(items),
        "items_by_type": dict(Counter(i["item_type"] for i in items).most_common()),
        "items_by_pdf_count": {"0": pdf_counts[0], "1": pdf_counts[1],
                               "2+": sum(v for k, v in pdf_counts.items() if k >= 2)},
        "attachments_by_link_mode": dict(Counter(a["link_mode"] for _, a in atts).most_common()),
        "path_sources": dict(Counter(a["path_source"] for _, a in atts).most_common()),
        "pdf_files": len(pdfs),
        "pdf_missing": sorted(a["attachment_key"] for _, a in pdfs if a["exists"] is False),
        "pdf_unresolved": sorted(a["attachment_key"] for _, a in pdfs if a["exists"] is None),
        "pdf_not_starting_with_pdf": sorted(a["attachment_key"] for _, a in pdfs if a["starts_with_pdf"] is False),
        "pdf_mime_wrapped": sorted(wrapped),
        "dup_sha256": {s: sorted(k) for s, k in sorted(sha_items.items()) if len(k) > 1},
        "dup_doi": {d: sorted(k) for d, k in sorted(doi_items.items()) if len(k) > 1},
    }


def _keys(keys: List[str]) -> str:
    """Up to five keys, all with --verbose; nothing for an empty list."""
    return f"({examples(keys)})" if keys else ""


def format_summary(s: Dict[str, Any], verbose: bool = True) -> str:
    """The inventory summary; the duplicate lists in full only with --verbose."""
    lines = [f"Library version {s['library_version']}"
             + (f" (changed during read: {s['library_versions_seen']})" if len(s["library_versions_seen"]) > 1 else ""),
             f"Top-level items: {s['items']}",
             "  " + ", ".join(f"{k} {v}" for k, v in s["items_by_type"].items()),
             "Items by PDF attachments (file-backed): " + ", ".join(f"{k}: {v}" for k, v in s["items_by_pdf_count"].items()),
             "Attachments by link mode: " + ", ".join(f"{k} {v}" for k, v in s["attachments_by_link_mode"].items()),
             "Path source: " + ", ".join(f"{k} {v}" for k, v in s["path_sources"].items()),
             f"PDF files: {s['pdf_files']}",
             *(f"  {label}: {len(s[key])} {_keys(s[key])}".rstrip()
               for label, key in (("missing on disk", "pdf_missing"), ("unresolved path", "pdf_unresolved"),
                                  ("not starting with %PDF-", "pdf_not_starting_with_pdf"),
                                  ("MIME-wrapped", "pdf_mime_wrapped")))]
    lines.append(f"Same sha256 on different items: {len(s['dup_sha256'])}")
    lines += [f"  {sha[:12]}: {', '.join(keys)}" for sha, keys in s["dup_sha256"].items()] if verbose else []
    lines.append(f"Same DOI on different items: {len(s['dup_doi'])}")
    lines += [f"  {doi}: {', '.join(keys)}" for doi, keys in s["dup_doi"].items()] if verbose else []
    return "\n".join(lines)
