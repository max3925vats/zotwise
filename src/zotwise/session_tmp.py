"""Where model sessions run: a folder in the system temp folder, outside the repository."""

import hashlib
import tempfile
from pathlib import Path


def session_tmp(data_dir: Path) -> Path:
    """The parent of every model session's working folder (and of the Batch API routes' build folders).

    Claude Code loads the CLAUDE.md of every folder above its working folder. A session under the repository, as
    under the default `data/`, would load the repository's agent instructions into a skill run; the system temp
    folder holds none. The name carries a digest of the data folder, so two checkouts, or a test's data folder,
    never share or clear each other's session folders.
    """
    digest = hashlib.sha256(str(data_dir.resolve()).encode("utf-8")).hexdigest()[:12]
    return Path(tempfile.gettempdir()) / f"zotwise-{digest}"
