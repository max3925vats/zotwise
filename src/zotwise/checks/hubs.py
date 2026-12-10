"""Hubs the ask server cannot read.

`concept()` in the ask server reads a concept's hub by the `hub_path` the corpus database gives it. A path that is
not a readable file in the vault (missing, a folder, an iCloud placeholder that will not open) makes that concept
unreadable to ask, so `zotwise check` counts them. Read only: the corpus database and the vault's hub files.
"""

import sqlite3
from pathlib import Path
from typing import List, Optional, Tuple

from ..config import Config

SHOWN = 10


def _readable(vault: Path, rel: str) -> bool:
    """True when the path stays inside the vault and opens for reading (one byte is enough to prove it)."""
    root = vault.resolve()
    target = (vault / rel).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        return False
    try:
        with target.open("rb") as fh:
            fh.read(1)
    except OSError:
        return False
    return True


def unreadable_hubs(cfg: Config) -> Optional[Tuple[int, List[str]]]:
    """(how many, up to SHOWN canonical names) of concepts whose hub_path is not a readable vault file.

    None when the corpus database is missing or has no concepts table, so the caller can say it is not known.
    """
    path = cfg.corpus_db_path
    if not path.is_file():
        return None
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        rows = conn.execute("SELECT canonical, hub_path FROM concepts WHERE hub_path IS NOT NULL "
                            "AND hub_path != '' ORDER BY canonical").fetchall()
    except sqlite3.OperationalError:
        return None
    finally:
        conn.close()
    bad = [name for name, rel in rows if not _readable(cfg.vault_root, rel)]
    return len(bad), bad[:SHOWN]


def hub_line(cfg: Config) -> str:
    """The one report line: the count, and the first names when there are any."""
    found = unreadable_hubs(cfg)
    if found is None:
        return "Hubs ask cannot read: not known (no corpus database; run `zotwise db build`)"
    count, names = found
    if not count:
        return "Hubs ask cannot read: 0"
    more = f" +{count - len(names)} more" if count > len(names) else ""
    return f"Hubs ask cannot read: {count}: {', '.join(names)}{more}"


__all__ = ["hub_line", "unreadable_hubs"]
