"""Machine-owned frontmatter keys, merged in ruamel round-trip mode."""

import hashlib
import io
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap, CommentedSeq

from .errors import RenderError
from .head import supporting_information
from .zotero_meta import PaperView

BUCKET_ARRAYS = ("quantitative_results", "exhibits", "key_citations")

# Retired machine keys: cut or renamed by earlier versions of the note format.
RETIRED_KEYS = ("stem", "item_type", "null_count", "source_issues_count",
                "n_quantitative_results", "n_key_citations", "n_unextractable",
                # citekey became zotero_key; source_pdf gave way to the Zotero links.
                "citekey", "source_pdf")
PAPER_TAG_PREFIX = "paper/"


def _yaml() -> YAML:
    yaml = YAML(typ="rt")
    yaml.width = 100_000          # never fold long titles; folding would churn diffs
    yaml.indent(mapping=2, sequence=4, offset=2)   # matches Obsidian's own list style
    yaml.preserve_quotes = True
    return yaml


def _count(container: Dict[str, Any], key: str) -> Optional[int]:
    """None when the array is absent from the JSON, len() when present (absent vs empty)."""
    if key not in container:
        return None
    return len(container[key] or [])


def machine_keys(record: Dict[str, Any], view: PaperView, json_bytes: bytes) -> Dict[str, Any]:
    """The exact machine key set, in its fixed order. `record` carries the resolved bib."""
    bib, src, q = record.get("bib") or {}, record.get("source") or {}, record.get("quality") or {}
    conf_fields = sorted(k[: -len("_conf")] for k, v in record.items() if k.endswith("_conf") and v == "absent")
    return {
        "type": "paper",
        "zotero_key": view.item_key,
        "attachment_key": view.attachment_key,
        "title": bib.get("title"),
        "authors": list(bib.get("authors") or []),
        "year": bib.get("year"),
        "venue": bib.get("venue"),
        "doi": bib.get("doi"),
        "pages": src.get("pages"),
        "pages_unverified": q.get("pages_unverified"),
        "study_type": record.get("study_type"),
        "study_type_secondary": record.get("study_type_secondary"),
        "scale": record.get("scale"),
        "supporting_information": supporting_information(record),
        "overall_confidence": q.get("overall_confidence"),
        "flag_for_review": q.get("flag_for_review"),
        "absent_fields": conf_fields,
        "n_source_issues": _count(q, "source_issues"),
        "n_results": _count(record, "quantitative_results"),
        "n_exhibits": _count(record, "exhibits"),
        "n_citations": _count(record, "key_citations"),
        "n_unextracted": _count(q, "unextractable"),
        "skill_version": src.get("skill_version"),
        "model": src.get("model"),
        "extracted_at": src.get("extracted_at"),
        "extraction_sha256": hashlib.sha256(json_bytes).hexdigest(),
        "pdf_sha256": src.get("pdf_sha256"),          # null before skill 0.6.0
        "metadata_mismatch": list(view.mismatch),     # always present: absence is a claim
        "in_zotero": view.in_zotero,
        "tags": paper_tags(record),
    }


def paper_tags(record: Dict[str, Any]) -> List[str]:
    """Machine part of `tags`."""
    types = (record.get("study_type"), record.get("study_type_secondary"))
    return [f"{PAPER_TAG_PREFIX}{t}" for t in types if t]


def _user_tags(existing: Any, prefix: str, note: Path) -> List[Any]:
    """Tags outside the machine prefix, in their existing order.

    Raises:
        RenderError: When the hand-written `tags` is neither a list nor a string, naming the note.
    """
    if existing is None:
        return []
    if isinstance(existing, str):
        # Obsidian accepts a bare string and reads `a, b` as two tags; keep each one.
        existing = [t.strip() for t in existing.split(",") if t.strip()]
    if not isinstance(existing, list):
        raise RenderError(f"{note.name}: frontmatter `tags` is not a list or a string")
    return [t for t in existing if not str(t).startswith(prefix)]


def _as_yaml_value(value: Any) -> Any:
    if isinstance(value, list):
        seq = CommentedSeq(value)
        return seq
    return value


def _plain(value: Any) -> Any:
    """Compare loaded YAML values with Python values, ignoring ruamel wrapper types."""
    if isinstance(value, list):
        return [_plain(v) for v in value]
    if isinstance(value, str):
        return str(value)
    return value


def load_roundtrip(text: str) -> Any:
    """Frontmatter text in ruamel round-trip mode, the form `merge` edits. Raises what ruamel raises."""
    return _yaml().load(text) if text.strip() else CommentedMap()


def merge(existing_yaml: Optional[str], keys: Dict[str, Any], note: Path,
          tag_prefix: str = PAPER_TAG_PREFIX, retired_keys: Sequence[str] = RETIRED_KEYS,
          loaded: Any = None) -> str:
    """Return frontmatter text with machine keys set and every other key preserved.

    `keys["tags"]` is the machine part only; tags without `tag_prefix` already in
    the note are kept after it. Pass C calls this with its own prefix and no retired keys.
    `loaded` is `existing_yaml` already parsed by load_roundtrip (pass B's note scan), so it is not
    parsed twice; it is changed in place. When no machine key changes, the existing text is returned
    as it is, after the round-trip check.

    Raises:
        RenderError: When existing frontmatter does not survive a load/dump round trip.
    """
    yaml = _yaml()
    if existing_yaml is None:
        data = CommentedMap()
    else:
        try:
            data = loaded if loaded is not None else load_roundtrip(existing_yaml)
        except Exception as exc:  # ruamel raises several unrelated error types
            raise RenderError(f"{note.name}: frontmatter does not parse: {exc}") from exc
        if not isinstance(data, CommentedMap):
            raise RenderError(f"{note.name}: frontmatter is not a mapping")
        if _dump(yaml, data) != existing_yaml:
            raise RenderError(f"{note.name}: frontmatter does not round-trip byte-identically")
    keys = dict(keys)
    if "tags" in keys:
        keys["tags"] = [*keys["tags"], *_user_tags(data.get("tags"), tag_prefix, note)]
    retired = [key for key in retired_keys if key in data]
    changed = bool(retired)
    for key in retired:
        # Keys an earlier version of this renderer owned. Removing exactly these, and
        # nothing else, keeps "preserve unknown keys" true for human-added keys.
        del data[key]
    for key, value in keys.items():
        # Skip unchanged values so their existing scalar style is left alone.
        if key in data and _plain(data[key]) == value:
            continue
        data[key] = _as_yaml_value(value)
        changed = True
    order = [*keys, *(k for k in data if k not in keys)]
    if existing_yaml is not None and not changed and list(data) == order:
        # Nothing to change, and the round trip above showed the text is exactly what a dump writes.
        return existing_yaml
    if list(data) != order:
        # Machine keys in their fixed order on every render, other keys below in their
        # existing order. New keys (type, tags) would otherwise append at the bottom.
        # Rebuilt only when out of order, so an ordered map keeps its exact bytes.
        ordered = CommentedMap()
        for key in order:
            ordered[key] = data[key]
        data = ordered
    return _dump(yaml, data)


def _dump(yaml: YAML, data: CommentedMap) -> str:
    buf = io.StringIO()
    yaml.dump(data, buf)
    return buf.getvalue()
