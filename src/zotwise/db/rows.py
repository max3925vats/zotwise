"""One corpus record to its rows in every per-paper table. Pure.

A field a skill version does not have is null: absent and null read the same here, so 0.5.2 records
(string concepts, no used_as) and 0.6.0 records (concept objects) load through one path.
"""

import json
import logging
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional, Tuple

from ..equations.store import Current as FillStore
from ..refs.crossref import string_hash
from ..refs.graph import RefsView
from ..render.concepts import BUCKETS, ConceptIndex, concept_name, concept_used_as, normalize
from ..render.labels import assign_labels
from ..render.paths import PAPER_DIR
from ..render.zotero_meta import Snapshot, paper_view
from .schema import LIST_FIELDS, PROSE_FIELDS

logger = logging.getLogger(__name__)
Rows = Dict[str, List[Tuple[Any, ...]]]


def value(x: Any) -> Any:
    """SQLite takes text, numbers and null as they are; a bool becomes 0 or 1, anything nested JSON."""
    if isinstance(x, bool):
        return int(x)
    if x is None or isinstance(x, (str, int, float)):
        return x
    return json.dumps(x, ensure_ascii=False)


def _items(record: Dict[str, Any], field: str) -> List[Any]:
    got = record.get(field)
    return got if isinstance(got, list) else []


def _dicts(record: Dict[str, Any], field: str) -> List[Dict[str, Any]]:
    return [x for x in _items(record, field) if isinstance(x, dict)]


def _mapping(record: Dict[str, Any], field: str) -> Dict[str, Any]:
    # An object field that holds anything else (a string source, a list quality) reads as empty.
    got = record.get(field)
    return got if isinstance(got, dict) else {}


def _paper(key: str, folder: str, record: Dict[str, Any], snapshot: Snapshot,
           notenames: Dict[str, str], paper_dir: PurePosixPath = PAPER_DIR) -> Tuple[Any, ...]:
    source = _mapping(record, "source")
    quality = _mapping(record, "quality")
    bib = paper_view(key, record, snapshot).bib
    item_type = (snapshot.get(key) or {}).get("item_type") or _mapping(record, "bib").get("item_type")
    note = f"{paper_dir}/{notenames[key]}.md" if key in notenames else None
    prose = [value(record.get(c)) for f in PROSE_FIELDS for c in (f, f"{f}_conf")]
    # value() everywhere: one malformed field must not fail the build for the whole library.
    return (key, note, value(source.get("skill_version") or folder), value(source.get("model")),
            value(source.get("extracted_at")), value(bib.get("title")), value(bib.get("year")),
            value(bib.get("venue")), value(bib.get("doi")), value(item_type), value(record.get("study_type")),
            value(record.get("study_type_secondary")), value(record.get("scale")),
            value(quality.get("overall_confidence")), value(quality.get("flag_for_review")), *prose)


def _authors(key: str, snapshot: Snapshot) -> List[Tuple[Any, ...]]:
    creators = [c for c in (snapshot.get(key) or {}).get("creators") or [] if c.get("type") == "author"]
    # A single-field creator (an institution) has only `name`; it stands in as the last name.
    return [(key, i, c.get("last") or c.get("name"), c.get("first")) for i, c in enumerate(creators, 1)]


def _concepts(key: str, record: Dict[str, Any], index: ConceptIndex) -> List[Tuple[Any, ...]]:
    out: List[Tuple[Any, ...]] = []
    seen = set()
    for bucket in BUCKETS:
        for item in (record.get("concepts") or {}).get(bucket) or []:
            raw = concept_name(item)
            if not normalize(raw):
                continue
            canonical = index.resolve(raw)
            # An index miss keeps its own normalized key, which then fails the join check: the
            # database is only swapped in when it agrees with concepts.yaml.
            ckey = index.concept_key(canonical) if canonical else normalize(raw)
            row = (key, ckey, bucket, raw, concept_used_as(item))   # both str or None by construction
            if row not in seen:
                seen.add(row)
                out.append(row)
    return out


def _equations(key: str, record: Dict[str, Any], fills: Optional[FillStore] = None) -> List[Tuple[Any, ...]]:
    eqs = _dicts(record, "key_equations")
    # The render already warned about any label collision in this paper.
    labels: List[Optional[str]] = [lab.display for lab in assign_labels(eqs, key, warn=False)]
    # A stored transcription of this extraction fills a null expression; an
    # extracted expression always wins. expression_source is paper, page_image or null.
    source = record.get("source")
    at = str(source.get("extracted_at") or "") if isinstance(source, dict) else ""
    filled = fills.for_item(key, at) if fills is not None else {}
    out = []
    for i, (e, label) in enumerate(zip(eqs, labels), 1):
        expr, origin, confidence = value(e.get("expression")), None, None
        if isinstance(expr, str) and not expr.strip():
            expr = None
        if expr is not None:
            origin = "paper"
        elif i in filled:
            expr, origin, confidence = filled[i].expression, "page_image", filled[i].confidence
        out.append((key, i, label, expr, value(e.get("defines")), value(e.get("symbols")),
                    value(e.get("evidence_location")), origin, confidence))
    return out


def _key_citations(key: str, record: Dict[str, Any], view: Optional[RefsView]) -> List[Tuple[Any, ...]]:
    out = []
    for i, c in enumerate(_dicts(record, "key_citations"), 1):
        ref = c.get("reference_string")
        cited, doi = view.link(key, ref) if view is not None else (None, None)
        out.append((key, i, value(c.get("ref_marker")), value(ref), string_hash(ref) if isinstance(ref, str) else None,
                    value(c.get("relation")), value(c.get("citing_sentence")), value(c.get("context")), doi, cited))
    return out


def _issues(key: str, record: Dict[str, Any]) -> List[Tuple[Any, ...]]:
    quality = _mapping(record, "quality")
    out: List[Tuple[Any, ...]] = []
    for x in _items(quality, "source_issues"):
        if isinstance(x, dict):
            out.append((key, "source_issue", value(x.get("what")), value(x.get("where")), value(x.get("reason")),
                        value(x.get("ruled_out"))))
    for x in _items(quality, "unextractable"):
        if isinstance(x, dict):
            out.append((key, "unextractable", value(x.get("what")), value(x.get("where")), value(x.get("reason")),
                        None))
    for x in _items(quality, "flag_reasons"):
        out.append((key, "flag_reason", value(x), None, None, None))
    return out


def _fts(key: str, record: Dict[str, Any]) -> List[Tuple[Any, ...]]:
    """One row per paper per text field; list-shaped fields are joined, one entry per line."""
    out: List[Tuple[Any, ...]] = []
    for field in PROSE_FIELDS:
        if isinstance(record.get(field), str) and record[field].strip():
            out.append((key, field, record[field]))
    joined = {f: [x for x in _items(record, f) if isinstance(x, str)] for f in LIST_FIELDS}
    joined["results"] = [q["claim"] for q in _dicts(record, "quantitative_results") if isinstance(q.get("claim"), str)]
    joined["exhibits"] = [e["shows"] for e in _dicts(record, "exhibits") if isinstance(e.get("shows"), str)]
    out += [(key, f, "\n".join(texts)) for f, texts in joined.items() if texts]
    return out


def paper_rows(key: str, folder: str, record: Dict[str, Any], snapshot: Snapshot, notenames: Dict[str, str],
               index: ConceptIndex, view: Optional[RefsView], paper_dir: PurePosixPath = PAPER_DIR,
               fills: Optional[FillStore] = None, checks: Optional[Dict[Tuple[str, int], str]] = None) -> Rows:
    """Every per-paper table's rows for one record (not concepts, citations or related). `checks` are the
    paper's row check outcomes for this extraction (checks/store.for_extraction), None when unchecked."""
    c = checks or {}
    return {
        "papers": [_paper(key, folder, record, snapshot, notenames, paper_dir)],
        "authors": _authors(key, snapshot),
        "paper_concepts": _concepts(key, record, index),
        "results": [(key, i, value(q.get("claim")), value(q.get("value")), value(q.get("units")),
                     value(q.get("conditions")), value(q.get("evidence_location")), value(q.get("evidence_quote")),
                     c.get(("results", i))) for i, q in enumerate(_dicts(record, "quantitative_results"), 1)],
        "parameters": [(key, i, value(p.get("name")), value(p.get("value")), value(p.get("units")),
                        value(p.get("note")), c.get(("parameters", i)))
                       for i, p in enumerate(_dicts(record, "key_parameters"), 1)],
        "equations": _equations(key, record, fills),
        "exhibits": [(key, i, value(e.get("kind")), value(e.get("label")), value(e.get("shows")),
                      value(e.get("finding")), value(e.get("evidence_location")))
                     for i, e in enumerate(_dicts(record, "exhibits"), 1)],
        "list_items": [(key, f, i, value(x), value(record.get(f"{f}_conf")))
                       for f in LIST_FIELDS for i, x in enumerate(_items(record, f), 1)],
        "key_citations": _key_citations(key, record, view),
        "issues": _issues(key, record),
        "fts": _fts(key, record),
    }
