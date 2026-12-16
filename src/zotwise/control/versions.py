"""Which zotwise is running: the package version, the commit this process loaded when it started, and the
repository's commit now.

A chat's tool server is a long-lived process: after a pull it still runs the code it started with until the Claude
app is restarted, so its loaded commit is read once, when this module is first imported, and kept. The commit is
read from the repository's own files (HEAD, the branch's ref or packed-refs; a worktree's `.git` file names its
folder), never by running git, so the status stays a read of files. Outside a git checkout there is no commit.

Such a process runs older code only when the code it loads changed: `src/` (the package) or `scripts/` (what the
app's jobs run). A commit that touches only specs or docs leaves it current, so the two commits' folders are
compared, read from git's object files too.
"""

import hashlib
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from ..config import REPO_ROOT
from .git_objects import folder_ids

__all__ = ["APP_PAGE", "CODE_FOLDERS", "REPO_ROOT", "code_changed", "package_version", "page_hash", "read_commit", "section", "short"]

# The app's page, relative to the repository; the published app is behind only when this file changed.
APP_PAGE = "app/zotwise.html"
# The folders whose change means a running process runs older code.
CODE_FOLDERS = ("src", "scripts")


def _text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _git_dir(root: Path) -> Optional[Path]:
    """The checkout's git folder: `.git` itself, or the folder a worktree's `.git` file names."""
    dot = root / ".git"
    if dot.is_dir():
        return dot
    text = _text(dot)
    if text and text.startswith("gitdir:"):
        found = Path(text.split(":", 1)[1].strip())
        return found if found.is_absolute() else (root / found).resolve()
    return None


def _is_hash(text: str) -> bool:
    return len(text) == 40 and all(ch in "0123456789abcdef" for ch in text)


def _common_dir(git: Path) -> Path:
    """Where a worktree's branches and objects live: the main repository's folder (the git folder itself for a
    plain checkout)."""
    common_text = _text(git / "commondir")
    return (git / common_text).resolve() if common_text else git


def read_commit(root: Path) -> Optional[str]:
    """The full hash HEAD points at, or None when it cannot be read (not a checkout, a broken ref)."""
    git = _git_dir(root)
    if git is None:
        return None
    head = _text(git / "HEAD")
    if not head:
        return None
    if _is_hash(head):
        return head
    if not head.startswith("ref:"):
        return None
    ref = head.split(":", 1)[1].strip()
    # A worktree keeps its own HEAD; its branches live in the main repository's folder.
    common = _common_dir(git)
    for folder in (git, common):
        found = _text(folder / ref)
        if found and _is_hash(found):
            return found
    for folder in (git, common):
        for line in (_text(folder / "packed-refs") or "").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[1] == ref and _is_hash(parts[0]):
                return parts[0]
    return None


def page_hash(root: Path) -> Optional[str]:
    """The sha256 of the app's page as it is in the repository now, or None when there is none (an installed
    copy). The stamp records the same hash of the page it publishes, so the two differ only when the page itself
    changed; read from the file, no git, so the status still starts no process."""
    try:
        return hashlib.sha256((root / APP_PAGE).read_bytes()).hexdigest()
    except OSError:
        return None


def package_version() -> str:
    try:
        return metadata.version("zotwise")
    except metadata.PackageNotFoundError:
        return "unknown"


def short(commit: Optional[str]) -> str:
    return commit[:7] if commit else "unknown"


# The commit each repository had when this process first read it: for REPO_ROOT, at import, so it is the code this
# process loaded.
_LOADED: Dict[Path, Optional[str]] = {REPO_ROOT: read_commit(REPO_ROOT)}
# A commit's code folders never change, so each is read once per process.
_CODE: Dict[Tuple[Path, str], Optional[Dict[str, Optional[str]]]] = {}


def _code_of(root: Path, commit: str) -> Optional[Dict[str, Optional[str]]]:
    if (root, commit) not in _CODE:
        git = _git_dir(root)
        _CODE[root, commit] = None if git is None else folder_ids(_common_dir(git) / "objects", commit, CODE_FOLDERS)
    return _CODE[root, commit]


def code_changed(root: Path, loaded: Optional[str], now: Optional[str]) -> bool:
    """Whether `src/` or `scripts/` differ between the two commits. When either commit's folders cannot be read,
    two different commits count as changed: the process may run older code, and saying so costs only a restart."""
    if not loaded or not now or loaded == now:
        return False
    before, after = _code_of(root, loaded), _code_of(root, now)
    return before is None or after is None or before != after


def section(root: Path = REPO_ROOT) -> Dict[str, Any]:
    """{"version", "loaded_commit", "commit", "behind", "app_sha256"}: behind is true when the code this process
    loaded (`src/` or `scripts/`) differs from the repository's now (restart the process that serves it, the Claude
    app for a chat, to load it); a commit to specs or docs alone does not count. app_sha256 is the hash of the
    app's page in the repository now."""
    if root not in _LOADED:
        _LOADED[root] = read_commit(root)
    loaded, now = _LOADED[root], read_commit(root)
    return {"version": package_version(), "loaded_commit": loaded, "commit": now,
            "behind": code_changed(root, loaded, now), "app_sha256": page_hash(root)}
