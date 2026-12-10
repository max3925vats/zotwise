"""Duplicate content: two items still in Zotero whose newest JSONs share `bib.doi` or
`source.pdf_sha256` are both listed (`duplicate_content`)."""

from collections import defaultdict
from typing import Any, Dict, List, Set

from ..zotero.inventory import normalize_doi


def _dict(value: Any) -> Dict[str, Any]:
    return value if isinstance(value, dict) else {}


def duplicates(records: Dict[str, Dict[str, Any]], in_zotero: Set[str]) -> Dict[str, List[str]]:
    """Item key -> the other keys it shares a DOI or PDF hash with, sorted. Only items in Zotero count."""
    owners: Dict[str, Set[str]] = defaultdict(set)
    for key, record in records.items():
        if key not in in_zotero:
            continue
        bib = _dict(record.get("bib"))
        source = _dict(record.get("source"))
        doi = normalize_doi(bib.get("doi") if isinstance(bib.get("doi"), str) else None)
        sha = source.get("pdf_sha256") if isinstance(source.get("pdf_sha256"), str) else None
        if doi:
            owners[f"doi:{doi}"].add(key)
        if sha:
            owners[f"sha:{sha}"].add(key)
    out: Dict[str, Set[str]] = defaultdict(set)
    for keys in owners.values():
        if len(keys) > 1:
            for k in keys:
                out[k] |= keys - {k}
    return {k: sorted(v) for k, v in sorted(out.items())}
