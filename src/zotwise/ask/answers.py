"""`save_answer(title, markdown, question)`: the server's one write.

One new note in the answers folder, `<YYYY-MM-DD> <title>.md`, never an existing file: a name in use
gets ` (2)`, ` (3)` and so on, and the file is created exclusively, so even a race cannot overwrite.
"""

import json
from datetime import date
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import Config
from ..render.concepts import UNSAFE_CHARS
from .common import Refusal, obsidian_link

TITLE_MAX = 120
_MAX_SUFFIX = 99


def safe_title(title: str) -> str:
    """The title as a filename stem: characters Obsidian or the filesystem refuse become spaces; no path
    can be built from it (no separators, no leading dot)."""
    text = "".join(" " if c in UNSAFE_CHARS or ord(c) < 32 else c for c in title or "")
    text = " ".join(text.split()).strip(" .")
    if not text:
        raise Refusal("the title is empty once characters a filename cannot hold are removed")
    return text[:TITLE_MAX].rstrip(" .")


def _folder(cfg: Config) -> Path:
    """The answers folder, created if needed, only when it resolves inside the vault and apart from the
    paper, hub and briefing folders (a symlink cannot move it out)."""
    vault = cfg.vault_root.resolve()
    if not vault.is_dir():
        raise Refusal(f"vault {cfg.vault_root} not found")
    folder = cfg.vault_root / cfg.answers_dir
    resolved = folder.resolve()
    if not resolved.is_relative_to(vault) or resolved == vault:
        raise Refusal(f"answers_dir {cfg.answers_dir} resolves outside the vault")
    for name in ("paper_dir", "hub_dir", "briefing_dir", "sparse_dir"):
        other = (cfg.vault_root / getattr(cfg.layout, name)).resolve()
        if resolved == other or resolved.is_relative_to(other) or other.is_relative_to(resolved):
            raise Refusal(f"answers_dir {cfg.answers_dir} overlaps {name} once resolved")
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _yaml_str(value: str) -> str:
    # JSON strings are valid YAML double-quoted scalars, and escape anything a frontmatter line cannot hold.
    return json.dumps(value, ensure_ascii=False)


def save_answer(cfg: Config, title: str, markdown: str, question: str, today: Optional[date] = None) -> Dict[str, Any]:
    if not (markdown or "").strip():
        raise Refusal("nothing to save: the answer is empty")
    if not (question or "").strip():
        raise Refusal("give the question the answer replies to; it goes in the note's frontmatter")
    stem = f"{(today or date.today()).isoformat()} {safe_title(title)}"
    folder = _folder(cfg)
    head = "\n".join(["---", "type: answer", f"date: {(today or date.today()).isoformat()}",
                      f"title: {_yaml_str(title.strip())}", f"question: {_yaml_str(question.strip())}", "---", ""])
    body = head + "\n" + markdown.rstrip() + "\n"
    for n in range(1, _MAX_SUFFIX + 1):
        path = folder / (f"{stem}.md" if n == 1 else f"{stem} ({n}).md")
        try:
            # "x": create only; an existing file raises and the next suffix is tried.
            with path.open("x", encoding="utf-8") as fh:
                fh.write(body)
        except FileExistsError:
            continue
        rel = path.relative_to(cfg.vault_root).as_posix()
        return {"saved": rel, "obsidian_link": obsidian_link(cfg.vault_root, rel)}
    raise Refusal(f"{_MAX_SUFFIX} answers named {stem!r} already; choose another title")
