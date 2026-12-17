"""Which zotwise is running: the package version, the commit this process loaded when it started, the repository's
commit now, and whether the code this process loaded is still the code in the folder.

A chat's tool server is a long-lived process: after a pull it still runs the code it started with until the Claude
app is restarted. The commit is read from the repository's own files (HEAD, the branch's ref or packed-refs; a
worktree's `.git` file names its folder), never by running git, so the status stays a read of files. Outside a git
checkout there is no commit.

Whether the process is behind is a digest of the code, not a comparison of commits: when this module is first
imported it hashes every file under `src/` (the package) and `scripts/` (what the app's jobs run), paths and
contents, and each status hashes them again. A commit that touches only specs or docs leaves the digest as it was,
and an edit not yet committed changes it, which is what a running process cares about: whether the files it would
load now are the ones it loaded.
"""

import hashlib
import os
from importlib import metadata
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import REPO_ROOT

__all__ = ["APP_PAGE", "CODE_FOLDERS", "REPO_ROOT", "code_digest", "package_version", "page_hash", "read_commit",
           "section", "short"]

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
    changed; read from the file, no git, so reading the versions starts no process (the jobs section alone runs
    `ps`, to tell a job's process from a later one with its id)."""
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


def _is_code(name: str) -> bool:
    """Files and folders a process loads or runs. Bytecode (`__pycache__`, written by every import) and hidden
    entries (`.mypy_cache`, `.DS_Store`, left by tools and Finder) change without the code changing, so they are
    left out; nothing hidden is tracked under these folders."""
    return not name.startswith(".") and name != "__pycache__" and not name.endswith((".pyc", ".pyo"))


def code_digest(root: Path) -> str:
    """The sha256 over every code file under `src/` and `scripts/`: each file's path (relative, so the same code in
    another folder gives the same digest) and contents, in a fixed order. A file that cannot be read counts by its
    path alone, so a later read that succeeds changes the digest. A few hundred small files: milliseconds."""
    digest = hashlib.sha256()
    for folder in CODE_FOLDERS:
        for here, dirs, files in os.walk(root / folder):
            dirs[:] = sorted(d for d in dirs if _is_code(d))
            for name in sorted(f for f in files if _is_code(f)):
                path = Path(here) / name
                rel = path.relative_to(root).as_posix().encode("utf-8")
                try:
                    body = path.read_bytes()
                except OSError:
                    body = b""
                    rel += b"\0unreadable"
                # Lengths first, so no path and body can run into the next and give the same bytes.
                digest.update(len(rel).to_bytes(8, "big") + rel + len(body).to_bytes(8, "big") + body)
    return digest.hexdigest()


# What each repository held when this process first read it: for REPO_ROOT, at import, so it is the code this
# process loaded.
_LOADED: Dict[Path, Optional[str]] = {REPO_ROOT: read_commit(REPO_ROOT)}
_LOADED_CODE: Dict[Path, str] = {REPO_ROOT: code_digest(REPO_ROOT)}


def section(root: Path = REPO_ROOT) -> Dict[str, Any]:
    """{"version", "loaded_commit", "commit", "behind", "app_sha256"}: behind is true when the files under `src/`
    or `scripts/` differ from those this process loaded (restart the process that serves it, the Claude app for a
    chat, to load them); a commit to specs or docs alone does not count, an edit not yet committed does.
    app_sha256 is the hash of the app's page in the repository now."""
    if root not in _LOADED:
        _LOADED[root] = read_commit(root)
        _LOADED_CODE[root] = code_digest(root)
    return {"version": package_version(), "loaded_commit": _LOADED[root], "commit": read_commit(root),
            "behind": code_digest(root) != _LOADED_CODE[root], "app_sha256": page_hash(root)}
