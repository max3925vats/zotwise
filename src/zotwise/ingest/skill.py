"""The pinned skill and the `claude -p` invocation.

The invocation and flags are the lab runner's (its run-batch.sh, where the skill is developed),
plus `item_key`. The repo's `.claude/skills/paper-extract` is a tracked relative symlink to
`skill/paper-extract`, the pinned copy, and `check_link` guards it.

The session runs with the run's temp folder as its working directory, so `acceptEdits` lets it
write there and nowhere else.
Claude Code loads project skills from the working directory's `.claude/skills/`, so `install_skill`
copies the pinned skill there before each session. The prompt names the PDF and the JSON relative
to that folder.
"""

import re
import shutil
from pathlib import Path
from typing import List, Optional

from ..config import DEFAULT_EFFORT, REPO_ROOT
from .tools import EXTRACT_TOOLS, tool_args

SKILL_DIR = REPO_ROOT / "skill" / "paper-extract"
SKILL_LINK = REPO_ROOT / ".claude" / "skills" / "paper-extract"
_VERSION = re.compile(r'"skill_version"\s*:\s*"(\d+\.\d+\.\d+)"')
_NAME = re.compile(r"^name:\s*([A-Za-z0-9][A-Za-z0-9_-]*)\s*$", re.M)


class SkillError(Exception):
    """The pinned skill is missing, unreadable, or declares no single version."""


def skill_version(skill_md: Path = SKILL_DIR / "SKILL.md") -> str:
    """The version the skill declares in its schema, exactly one (the lab runner's rule).

    Raises:
        SkillError: When the file is missing or declares zero or several versions.
    """
    try:
        found = set(_VERSION.findall(skill_md.read_text(encoding="utf-8")))
    except OSError as exc:
        raise SkillError(f"cannot read {skill_md}: {exc}") from None
    if len(found) != 1:
        raise SkillError(f"cannot determine skill_version from {skill_md} (found: {sorted(found)})")
    return found.pop()


def skill_name(skill_md: Path = SKILL_DIR / "SKILL.md") -> str:
    """The `name` in the skill's YAML frontmatter: the name the session loads it under and invokes it by
    (a lab variant such as md-paper-extract is installed as itself).

    Raises:
        SkillError: When the file is missing or its frontmatter has no `name`.
    """
    try:
        text = skill_md.read_text(encoding="utf-8")
    except OSError as exc:
        raise SkillError(f"cannot read {skill_md}: {exc}") from None
    parts = text.split("---", 2)
    found = _NAME.search(parts[1]) if text.startswith("---") and len(parts) == 3 else None
    if found is None:
        raise SkillError(f"{skill_md} has no `name` in its frontmatter")
    return found.group(1)


def check_link(link: Path = SKILL_LINK, target: Path = SKILL_DIR) -> None:
    """The skill `claude` loads must be the pinned copy.

    Raises:
        SkillError: When the symlink is missing or resolves elsewhere.
    """
    if not link.is_symlink() or link.resolve() != target.resolve():
        raise SkillError(f"{link} must be a symlink to {target}")


def _not_skill(folder: str, names: List[str]) -> List[str]:
    """Hidden entries (a lab folder's .git, .claude) and __pycache__ at any depth: the set the skill hash
    leaves out (experiment.plan.skill_hash), so the session gets the skill and nothing else."""
    return [n for n in names if n.startswith(".") or n == "__pycache__"]


def install_skill(workdir: Path, source: Path = SKILL_DIR, name: str = "paper-extract") -> Path:
    """Copy the pinned skill to <workdir>/.claude/skills/<name>, where the session loads it.
    A copy, not a link, so everything the session reads for the skill sits inside its folder."""
    dest = workdir / ".claude" / "skills" / name
    shutil.copytree(source, dest, ignore=_not_skill, dirs_exist_ok=True)
    return dest


def display_path(path: Path, base: Path = REPO_ROOT) -> str:
    """Relative to `base` (the session's working directory) when inside it, else absolute."""
    try:
        return path.resolve().relative_to(base.resolve()).as_posix()
    except ValueError:
        return str(path.resolve())


# The session loads nothing from the user's own Claude Code setup: user hooks and plugins would add instructions
# and tokens to every extraction.
# `--setting-sources project` reads only the session folder's project settings, so the user settings file
# (its hooks, enabled plugins, MCP servers, model and effort defaults) and the user CLAUDE.md are not loaded;
# the skill copied into the folder's .claude/skills/ still loads. `--strict-mcp-config` with no --mcp-config
# starts no MCP server at all. Not `--bare` (it never reads the OAuth login, so a subscription session cannot
# start) and not `--safe-mode` (it disables skills, so /paper-extract would not load).
ISOLATION = ["--setting-sources", "project", "--strict-mcp-config"]


def build_command(pdf: Path, out: Path, model: str, sha256_read: str, extracted_at: str, item_key: str,
                  cwd: Path = REPO_ROOT, effort: str = DEFAULT_EFFORT, pages: Optional[int] = None,
                  name: str = "paper-extract", extra: str = "") -> List[str]:
    """argv for one extraction, run in `cwd`. Paths are double-quoted inside the prompt, as in the lab,
    so a path with spaces cannot be mistaken for the key=value tokens. `pages` is left out when None
    (the skill then counts pages as it reads); a skill older than 0.6.1 ignores the key. `pdf` is the file the
    skill is invoked on (the Markdown for the experiment input modes), `name` the skill's own name and `extra` any
    further `key=value` tokens, placed right after that file (the mixed mode's `pdf="..."`)."""
    prompt = (f'/{name} "{display_path(pdf, cwd)}"' + (f" {extra}" if extra else "")
              + f' model_id={model} out="{display_path(out, cwd)}" '
              f"pdf_sha256={sha256_read} extracted_at={extracted_at} item_key={item_key}"
              + (f" pages={pages}" if pages is not None else ""))
    return ["claude", "-p", prompt,
            "--model", model,
            # Pinned, so a change in Claude Code's default effort never changes an extraction silently.
            "--effort", effort,
            # No shell command is allowed. Read needs no permission and acceptEdits lets Write create the JSON.
            # The session has only these tools at all: a permission mode alone leaves the full tool set.
            "--permission-mode", "acceptEdits", *tool_args(EXTRACT_TOOLS),
            *ISOLATION,
            "--output-format", "stream-json", "--verbose"]
