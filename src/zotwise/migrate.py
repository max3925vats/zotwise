"""`zotwise migrate-keys <version>`: the one-time move from stems to Zotero item keys.

For every stem matched in data/zotero/lab_match.json:
- data/out/<version>/<stem>.json becomes <item_key>.json, bytes unchanged;
- data/logs/<version>/<stem>.log becomes <item_key>.log;
- the note Literature/Extractions/<stem>.md gains `zotero_key` in its frontmatter
  (round trip, nothing else touched). Notes are not renamed here; pass B does that.

Idempotent: a JSON or log already under its item key, or a note already carrying its
key, is left alone. Everything is checked before anything moves: an unmatched stem or
any other problem stops the run with nothing changed. data/pdf_manifest.json stays
keyed by stem.
"""

import io
import json
import logging
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap

from .render.errors import RenderError
from .render.note_io import split_frontmatter, write_atomic
from .render.paths import PAPER_DIR

logger = logging.getLogger(__name__)


class MigrationError(Exception):
    """The migration found a problem and changed nothing."""


@dataclass
class Plan:
    renames: List[Tuple[Path, Path]] = field(default_factory=list)     # JSONs and logs
    notes: List[Tuple[Path, str, str]] = field(default_factory=list)   # note, item key, new text
    already: int = 0
    problems: List[str] = field(default_factory=list)


def load_mapping(lab_match: Path) -> Dict[str, str]:
    """Stem -> item key for every matched paper.

    Raises:
        MigrationError: When the file is missing or two stems claim one item key.
    """
    try:
        papers = json.loads(lab_match.read_text(encoding="utf-8"))["papers"]
    except FileNotFoundError:
        raise MigrationError(f"{lab_match} missing: run `zotwise zotero inventory` first") from None
    mapping = {p["stem"]: p["item_key"] for p in papers if p.get("status") == "matched" and p.get("item_key")}
    seen: Dict[str, str] = {}
    for stem, key in sorted(mapping.items()):
        if key in seen:
            raise MigrationError(f"{seen[key]!r} and {stem!r} both match item {key}")
        seen[key] = stem
    return mapping


def _yaml() -> YAML:
    # Same settings as the renderer's frontmatter merge, so the round trip check means the same.
    yaml = YAML(typ="rt")
    yaml.width = 100_000
    yaml.indent(mapping=2, sequence=4, offset=2)
    yaml.preserve_quotes = True
    return yaml


def _dump(yaml: YAML, data: CommentedMap) -> str:
    buf = io.StringIO()
    yaml.dump(data, buf)
    return buf.getvalue()


def keyed_note(note: Path, key: str) -> Optional[str]:
    """The note's text with `zotero_key` added after `type`; None when it already carries the key.

    Raises:
        MigrationError: Unparseable frontmatter, a non-identical round trip, or a different key.
    """
    content = note.read_text(encoding="utf-8")
    try:
        fm, body = split_frontmatter(content, note)
    except RenderError as exc:
        raise MigrationError(str(exc)) from None
    yaml = _yaml()
    try:
        data = yaml.load(fm)
    except Exception as exc:  # ruamel raises several unrelated error types
        raise MigrationError(f"{note.name}: frontmatter does not parse: {exc}") from None
    if not isinstance(data, CommentedMap) or _dump(yaml, data) != fm:
        raise MigrationError(f"{note.name}: frontmatter does not round-trip byte-identically")
    if "zotero_key" in data:
        if data["zotero_key"] != key:
            raise MigrationError(f"{note.name}: carries zotero_key {data['zotero_key']}, lab match says {key}")
        return None
    # Next to `type`, where the note's frontmatter order puts it; pass B restores the full order on its render anyway.
    at = list(data).index("type") + 1 if "type" in data else 0
    data.insert(at, "zotero_key", key)
    return f"---\n{_dump(yaml, data)}---\n{body}"


def _plan_file(plan: Plan, folder: Path, stem: str, key: str, suffix: str) -> None:
    old, new = folder / f"{stem}{suffix}", folder / f"{key}{suffix}"
    if old.exists() and new.exists():
        plan.problems.append(f"{old.name} and {new.name} both exist")
    elif old.exists():
        plan.renames.append((old, new))
    elif new.exists():
        plan.already += 1


def build_plan(version: str, data_dir: Path, vault: Path) -> Plan:
    """Check everything, change nothing."""
    mapping = load_mapping(data_dir / "zotero" / "lab_match.json")
    keys = set(mapping.values())
    corpus, logs = data_dir / "out" / version, data_dir / "logs" / version
    plan = Plan()
    if not corpus.is_dir():
        raise MigrationError(f"{corpus} is not a directory")
    for path in sorted(corpus.glob("*.json")):
        if path.stem not in mapping and path.stem not in keys:
            plan.problems.append(f"{path.name}: stem has no match in lab_match.json")
    for stem, key in sorted(mapping.items()):
        _plan_file(plan, corpus, stem, key, ".json")
        _plan_file(plan, logs, stem, key, ".log")
    for log in sorted(logs.glob("*.log")) if logs.is_dir() else []:
        if log.stem not in mapping and log.stem not in keys:
            plan.problems.append(f"{log.name}: stem has no match in lab_match.json")
    notes = vault / PAPER_DIR
    for stem, key in sorted(mapping.items()):
        note = notes / f"{stem}.md"
        if not note.exists():
            continue
        try:
            text = keyed_note(note, key)
        except MigrationError as exc:
            plan.problems.append(str(exc))
            continue
        if text is None:
            plan.already += 1
        else:
            plan.notes.append((note, key, text))
    return plan


def _write(note: Path, text: str) -> None:
    write_atomic(note, text)


def run_migrate(version: str, data_dir: Path, vault: Path, dry_run: bool = False) -> int:
    """Exit code 0 on success (including nothing to do), 1 when stopped with nothing changed."""
    try:
        plan = build_plan(version, data_dir, vault)
    except MigrationError as exc:
        logger.error("migrate-keys stopped, nothing changed: %s", exc)
        return 1
    if plan.problems:
        for problem in plan.problems:
            logger.error("migrate-keys: %s", problem)
        logger.error("migrate-keys stopped on %d problem(s), nothing changed", len(plan.problems))
        return 1
    prefix = "dry-run " if dry_run else ""
    for old, new in plan.renames:
        logger.info("%srename %s/%s -> %s", prefix, old.parent.name, old.name, new.name)
        if not dry_run:
            os.rename(old, new)
    for note, key, text in plan.notes:
        logger.info("%szotero_key %s -> %s", prefix, key, note.name)
        if not dry_run:
            _write(note, text)
    logger.info("migrate-keys%s: %d file(s) renamed, %d note(s) keyed, %d already done",
                " (dry run)" if dry_run else "", len(plan.renames), len(plan.notes), plan.already)
    return 0
