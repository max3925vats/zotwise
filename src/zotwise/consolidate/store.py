"""The merges files in <data_dir>/: concepts_merges.yaml (decisions pass A
applies), merges_review.yaml (pending), merges_rejected.yaml and merges_reverted.yaml.

Appending keeps every existing byte (unless the result would not read back, when the file is written whole);
removing entries goes through ruamel's round-trip mode, so comments and the other entries stay as written.
"""

import io
import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Sequence

from ruamel.yaml import YAML

from ..config import Config
from .deciders import OWNER

logger = logging.getLogger(__name__)

REVIEW_FILE, REJECTED_FILE, REVERTED_FILE = "merges_review.yaml", "merges_rejected.yaml", "merges_reverted.yaml"
# Keys a pending entry carries besides its merges-file keys; they are dropped when it is accepted.
PENDING_KEYS = ("id", "proposed_by")


class StoreError(Exception):
    """A merges file that does not parse or is not a list."""


def review_path(cfg: Config) -> Path:
    return cfg.data_dir / REVIEW_FILE


def rejected_path(cfg: Config) -> Path:
    return cfg.data_dir / REJECTED_FILE


def reverted_path(cfg: Config) -> Path:
    return cfg.data_dir / REVERTED_FILE


def names_in(entry: Dict[str, Any]) -> List[str]:
    """Every concept name an entry names, in any verb."""
    names: List[str] = []
    for key in ("absorb_into", "broader"):
        if isinstance(entry.get(key), str):
            names.append(entry[key])
    for key in ("absorb", "narrower", "relate"):
        value = entry.get(key)
        if isinstance(value, list):
            names += [n for n in value if isinstance(n, str)]
    return names


def read_entries(path: Path) -> List[Dict[str, Any]]:
    """The file's entries; an absent or empty file has none.

    Raises:
        StoreError: When it does not parse or its top level is not a list of mappings.
    """
    if not path.exists():
        return []
    try:
        rows = YAML(typ="safe", pure=True).load(path.read_text(encoding="utf-8")) or []
    except Exception as exc:  # ruamel raises several unrelated error types
        raise StoreError(f"{path.name} does not parse: {str(exc).splitlines()[0] if str(exc) else exc}") from None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise StoreError(f"{path.name}: top level must be a list of entries")
    return rows


def _dump(entries: Sequence[Dict[str, Any]]) -> str:
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = None
    yaml.width = 100_000
    yaml.allow_unicode = True
    # ruamel.yaml declares this attribute as None, so its hints reject the bool it accepts at run time.
    yaml.sort_base_mapping_type_on_output = False  # type: ignore[assignment]
    buf = io.StringIO()
    yaml.dump([dict(e) for e in entries], buf)
    return buf.getvalue()


def append_entries(path: Path, entries: Sequence[Dict[str, Any]]) -> None:
    """Add entries at the end, every existing byte kept. A file holding no entries (absent, empty, `[]`)
    is written fresh. When the appended text would not read back as the old entries then the new ones (a
    hand-written file in flow style, say), the file is written whole instead, its comments lost but every entry
    kept."""
    if not entries:
        return
    existing = read_entries(path)   # never append to a file that does not parse
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    if not existing and text.strip() in ("", "[]"):
        text = ""
    elif text and not text.endswith("\n"):
        text += "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    added = _dump(entries)
    tmp.write_text(text + ("\n" if text else "") + added, encoding="utf-8")
    # Compared as read back, so values the dump turns into plain YAML (tuples become lists) still match.
    want = existing + (YAML(typ="safe", pure=True).load(added) or [])
    try:
        appended_ok = read_entries(tmp) == want
    except StoreError:
        appended_ok = False
    if not appended_ok:
        logger.warning("%s: adding entries at the end would not read back; the file is written whole, without "
                       "its comments", path.name)
        tmp.write_text(_dump(want), encoding="utf-8")
    tmp.replace(path)


def remove_entries(path: Path, drop: Iterable[int]) -> None:
    """Remove the entries at these positions, keeping comments and the others as written."""
    drop = set(drop)
    if not drop:
        return
    yaml = YAML()   # round-trip
    yaml.width = 100_000
    data = yaml.load(path.read_text(encoding="utf-8")) or []
    for i in sorted(drop, reverse=True):
        del data[i]
    buf = io.StringIO()
    if data:
        yaml.dump(data, buf)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(buf.getvalue() or "[]\n", encoding="utf-8")
    tmp.replace(path)


def accepted(entry: Dict[str, Any]) -> Dict[str, Any]:
    """A pending entry as it goes into concepts_merges.yaml: merges-file keys only, `decided_by: owner`."""
    out = {k: v for k, v in entry.items() if k not in PENDING_KEYS and k != "decided_by"}
    out["decided_by"] = OWNER
    return out
