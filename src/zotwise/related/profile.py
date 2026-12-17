"""The paper profile that gets embedded for content similarity.

Plain text, one labelled line per field, in this order:
the title, the concept names (without used_as), core_finding, comparison_to_prior, then
background_motivation. The model cuts text past its input limit from the end, so background goes
first. A field the record lacks is left out. The title follows the note's rule, Zotero first and the JSON second; the
concept names are the JSON's own, so a merge decision never changes a profile or forces a re-embed.
"""

import json
from pathlib import Path
from typing import Any, Dict, List, Sequence, Tuple

from ..render.concepts import BUCKETS, concept_name
from ..render.zotero_meta import Snapshot, paper_view

FIELDS: Tuple[Tuple[str, str], ...] = (
    ("core_finding", "Core finding"),
    ("comparison_to_prior", "Relation to prior work"),
    ("background_motivation", "Background"),
)


def _clean(value: Any) -> str:
    # One line per label: internal line breaks would read as a new, unlabelled line.
    return " ".join(value.split()) if isinstance(value, str) else ""


def profile_text(key: str, record: Dict[str, Any], snapshot: Snapshot) -> str:
    lines: List[str] = []
    title = _clean(paper_view(key, record, snapshot).bib.get("title"))
    if title:
        lines.append(f"Title: {title}")
    seen = set()
    for bucket in BUCKETS:
        for item in (record.get("concepts") or {}).get(bucket) or []:
            name = _clean(concept_name(item))
            if not name or name.casefold() in seen:
                continue
            seen.add(name.casefold())
            lines.append(f"Concept: {name}")
    for field, label in FIELDS:
        value = _clean(record.get(field))
        if value:
            lines.append(f"{label}: {value}")
    return "\n".join(lines)


def corpus_profiles(paths: Sequence[Path], snapshot: Snapshot) -> Dict[str, str]:
    """Item key -> profile text, for every corpus JSON that parses as an object whose fields can be read."""
    out: Dict[str, str] = {}
    for path in paths:
        try:
            record = json.loads(path.read_bytes())
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(record, dict):
            continue
        try:
            out[path.stem] = profile_text(path.stem, record, snapshot)
        except (TypeError, AttributeError, KeyError, ValueError):
            # A field of the wrong shape (a hand edit or an old record): the render and the database build skip
            # and name the record, so here it simply gets no profile and the rest of the library is embedded.
            continue
    return out
