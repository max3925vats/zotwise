"""`zotwise discovery compact`: gives the space the tidy freed inside the files back to the disk.

SQLite keeps deleted rows' pages inside the file as free pages for later writes; VACUUM rewrites the file without
them. The store first, then the embedding cache. Never automatic: the tidy's summary line suggests it when much is
free. Both locks are taken by the caller, which refuses at once while either is held, since VACUUM rewrites the whole
file and must not run beside any other writer or reader of the store.

It refuses, writing nothing, when any file's disk has less free space than the larger file: VACUUM writes a full
new copy before the old one goes.
"""

import shutil
import sqlite3
from pathlib import Path
from typing import Callable, List, Optional, TextIO, Tuple

from ..config import Config
from ..console import alert, say
from ..exit_codes import EXIT_STOP
from .store import BUSY_TIMEOUT_S, store_path
from .tidy import megabytes

DiskFree = Callable[[Path], int]


def _disk_free(path: Path) -> int:
    return shutil.disk_usage(path).free


def file_size(path: Path) -> int:
    """The file and its write-ahead log, the space it takes on disk now."""
    wal = path.with_name(path.name + "-wal")
    return (path.stat().st_size if path.exists() else 0) + (wal.stat().st_size if wal.exists() else 0)


def _vacuum(path: Path) -> None:
    # Autocommit: VACUUM cannot run inside a transaction.
    conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_S, isolation_level=None)
    try:
        conn.execute("VACUUM")
        # A store in WAL mode wrote the new copy through its log; folding it back leaves the log empty.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()


def compact_command(cfg: Config, out: Optional[TextIO], disk_free: Optional[DiskFree] = None) -> int:
    """VACUUM the store, then the embedding cache, each that exists; the locks held by the caller."""
    files: List[Tuple[str, Path]] = [(name, p) for name, p in (("store", store_path(cfg.data_dir)),
                                                                 ("embedding cache", cfg.embeddings_path))
                                     if p.exists()]
    if not files:
        say("discovery compact: no store and no embedding cache yet; nothing to compact", out)
        return 0
    larger = max(file_size(p) for _, p in files)
    for name, p in files:
        free = (disk_free or _disk_free)(p.parent)
        if free < larger:
            alert(f"discovery compact: refused, nothing changed: the {name}'s disk has {megabytes(free)} free, less than the "
                  f"larger file ({megabytes(larger)}), which a compact needs while it writes the new copy", out)
            return EXIT_STOP
    for name, p in files:
        before = file_size(p)
        _vacuum(p)
        after = file_size(p)
        say(f"{name}: {megabytes(before)} before, {megabytes(after)} after ({megabytes(max(before - after, 0))} given back)", out)
    return 0
