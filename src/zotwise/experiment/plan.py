"""What an experiment run would do: its arm, its papers, what is already done.

Pure functions of the options, the Zotero snapshot and the files under <data_dir>/experiments/<NAME>/.
Nothing here writes.
"""

import hashlib
import json
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..ingest.collections import in_scope, resolve as resolve_collections
from ..ingest.extract import Extractor, run_claude
from ..ingest.input_modes import PDF
from ..ingest.queue import Candidate, file_pdfs, read_record
from ..ingest.skill import SKILL_DIR, SkillError, skill_name, skill_version
from .docling import NO_MARKDOWN, Markdown, find_markdown, usable_marker

NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MANIFEST = "manifest.jsonl"
REPORT = "report.md"
PINNED = "PINNED"


MISSING_CLAUDE = "The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH"


def claude_missing(extractor: Extractor) -> bool:
    """Whether a run would start the real `claude` and it is not on the PATH: a stop before anything is written
    (exit 2, unreachable), not a crash at the first session."""
    return extractor is run_claude and shutil.which("claude") is None


class PlanError(ValueError):
    """The options cannot make a plan: a bad name, an unknown paper or collection, an unreadable skill."""


def check_name(name: str) -> str:
    if not NAME_RE.match(name):
        raise PlanError(f"experiment name {name!r}: letters, digits, '.', '_' and '-' only, not starting with '.'")
    return name


def numbered(folder: Path, pattern: str) -> List[Tuple[int, Path]]:
    """(number, path) of every `pattern` match in the folder whose `*` part is a whole number, in number order:
    the repeat files (`proposals.*.yaml`) and the batch folders (`batch-*`). Anything else that matches, a
    `proposals.old.yaml` or a `batch-x` left by hand, is not one of them and is passed over."""
    head, _, tail = pattern.partition("*")
    out = []
    for path in folder.glob(pattern):
        middle = path.name[len(head):len(path.name) - len(tail)]
        if middle.isascii() and middle.isdigit():
            out.append((int(middle), path))
    return sorted(out)


def skill_hash(folder: Path) -> str:
    """sha256 over the skill's content: every file in the folder (relative path and bytes, in path order).
    Hidden entries and __pycache__ are left out (not part of the skill, differ between machines), and so is
    the top-level PINNED, which is production provenance: a lab copy and the pinned copy of one version hash
    alike. Hashes recorded before PINNED was left out stay as recorded."""
    digest = hashlib.sha256()
    files = sorted(p for p in folder.rglob("*") if p.is_file() and p.relative_to(folder) != Path(PINNED)
                   and not any(part.startswith(".") or part == "__pycache__" for part in p.relative_to(folder).parts))
    for path in files:
        digest.update(path.relative_to(folder).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return digest.hexdigest()


@dataclass(frozen=True)
class Arm:
    """One combination of model, effort and skill folder, and the folder its runs live in."""

    model: str
    effort: str
    skill_dir: Path
    skill_version: str
    skill_hash: str
    pinned: bool
    # The input mode (`pdf`, `md`, `mixed`), or for the API route its prefix (`api`,
    # `api-md`, `api-mixed`). Named as a prefix, except `pdf`, so every arm recorded before keeps its name.
    input: str = PDF
    skill: str = "paper-extract"        # the skill's frontmatter name

    @property
    def name(self) -> str:
        """[<input>_]<model>_<effort>, plus _<first 8 of the skill hash> when the skill is not the pinned copy."""
        prefix = "" if self.input == PDF else f"{self.input}_"
        return prefix + f"{self.model}_{self.effort}" + ("" if self.pinned else f"_{self.skill_hash[:8]}")


def make_arm(model: str, effort: str, skill_dir: Optional[Path], input_mode: str = PDF) -> Arm:
    """Raises PlanError when the skill folder has no readable SKILL.md with one version and a name."""
    folder = (skill_dir or SKILL_DIR).expanduser().resolve()
    if not (folder / "SKILL.md").is_file():
        raise PlanError(f"{folder} has no SKILL.md")
    try:
        version = skill_version(folder / "SKILL.md")
        name = skill_name(folder / "SKILL.md")
    except SkillError as exc:  # the message names the file
        raise PlanError(str(exc)) from None
    h = skill_hash(folder)
    # "The pinned copy" by content: a folder identical to skill/paper-extract is the same skill.
    return Arm(model, effort, folder, version, h, h == skill_hash(SKILL_DIR), input_mode, name)


def candidate(item: Dict[str, Any]) -> Optional[Candidate]:
    """The paper's one PDF from the snapshot, or None when it has none, several, or the file is missing."""
    pdfs = file_pdfs(item)
    if len(pdfs) != 1 or not pdfs[0].get("exists") or not pdfs[0].get("path"):
        return None
    pdf = pdfs[0]
    return Candidate(item_key=item["item_key"], title=item.get("title") or "", date_added=item.get("date_added"),
                     pdf_path=pdf.get("path"), sha256_zotero=pdf.get("sha256"),
                     attachment_key=pdf.get("attachment_key"), mime_wrapped=bool(pdf.get("mime_wrapped")),
                     reason=None)


def papers(items: Sequence[Dict[str, Any]], collections: List[Dict[str, Any]], keys: Optional[Sequence[str]],
           names: Optional[Sequence[str]], markdown: bool = False,
           marker: str = "") -> Tuple[List[Candidate], Dict[str, str], Dict[str, Markdown]]:
    """The papers in order (--items order, else date added newest first), those left out with why, and with
    `markdown` (the md and mixed input modes) each chosen paper's docling Markdown; a paper without one is
    left out. With both --items and --collection, only items in both (as ingest).

    Raises:
        PlanError: An ambiguous or unknown collection name.
    """
    by_key = {i["item_key"]: i for i in items}
    scope = None
    if names:
        try:
            scope = resolve_collections(names, collections)
        except ValueError as exc:
            raise PlanError(str(exc)) from None
    if keys:
        wanted = list(dict.fromkeys(keys))
    else:
        inside = [i for i in items if scope is not None and in_scope(i, scope)]
        wanted = [i["item_key"] for i in sorted(inside, key=lambda i: (i.get("date_added") or "", i["item_key"]),
                                                reverse=True)]
    chosen: List[Candidate] = []
    left: Dict[str, str] = {}
    found: Dict[str, Markdown] = {}
    marker = usable_marker(marker) if markdown else ""
    for key in wanted:
        item = by_key.get(key)
        if item is None:
            left[key] = "not in the Zotero snapshot"
        elif scope is not None and not in_scope(item, scope):
            left[key] = "outside --collection"
        elif (c := candidate(item)) is None:
            left[key] = "no single PDF on disk"
        elif markdown and (md := find_markdown(item, marker)) is None:
            left[key] = NO_MARKDOWN
        else:
            chosen.append(c)
            if markdown and md is not None:
                found[key] = md
    return chosen, left, found


def run_paths(root: Path, arm: Arm, key: str, n: int) -> Tuple[Path, Path]:
    """(JSON, transcript) of repeat n of one paper in one arm."""
    folder = root / arm.name
    return folder / f"{key}.{n}.json", folder / f"{key}.{n}.log"


def done(root: Path, arm: Arm, key: str, n: int) -> bool:
    """A run is done once its JSON is kept: an ok JSON, or one kept as a model mismatch (as ingest keeps it,
    never re-extracted automatically). A failed run's JSON went to _invalid/, so it is run again."""
    path = run_paths(root, arm, key, n)[0]
    return path.exists() and read_record(path) is not None


def read_manifest(root: Path) -> List[Dict[str, Any]]:
    path = root / MANIFEST
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue    # a line cut short by a kill
        if isinstance(row, dict):
            out.append(row)
    return out
