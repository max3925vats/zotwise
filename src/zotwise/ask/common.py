"""What every ask tool shares: the read-only database handle, refusals, links.

Every tool opens its files per call: the corpus database is rebuilt by atomic swap, so a handle kept
across calls would keep reading the old file.
"""

import re
import sqlite3
import urllib.parse
from pathlib import Path, PurePosixPath
from typing import Any, Dict, Iterable, Iterator, Optional

from contextlib import contextmanager

from ..config import Config
from ..render.zotero_meta import Snapshot, load_snapshot
from ..render.errors import RenderError

# Zotero item keys: eight characters from Zotero's alphabet. Checked before any lookup, so an argument
# can never reach a path or a query as anything else.
_ITEM_KEY = re.compile(r"^[A-Z0-9]{8}$")


class Refusal(Exception):
    """A call the server will not carry out; its message goes back to the model as the tool's answer."""


def item_key(value: str) -> str:
    key = (value or "").strip().upper()
    if not _ITEM_KEY.match(key):
        raise Refusal(f"{value!r} is not a Zotero item key (eight letters or digits, such as TEST0048)")
    return key


def connect_ro(path: Path) -> sqlite3.Connection:
    """A read-only connection: `mode=ro` stops writes to the file, `query_only` stops them in SQLite itself.

    Raises:
        Refusal: When the file does not exist (never created by opening it).
    """
    if not path.is_file():
        raise Refusal(f"{path.name} not found: run `zotwise db build` (or an ingest) first")
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only = 1")
    return conn


@contextmanager
def corpus(cfg: Config) -> Iterator[sqlite3.Connection]:
    conn = connect_ro(cfg.corpus_db_path)
    try:
        yield conn
    finally:
        conn.close()


def has_table(conn: sqlite3.Connection, name: str) -> bool:
    """A database built before a table existed (an older schema version) lacks it; tools say so."""
    return conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (name,)).fetchone() is not None


def snapshot(cfg: Config) -> Snapshot:
    """The Zotero snapshot, read per call; empty when it cannot be read (titles then come from the database)."""
    try:
        return load_snapshot(cfg.zotero_out_dir / "inventory.json")
    except RenderError:
        return {}


def obsidian_link(vault: Path, note_path: str) -> str:
    """`obsidian://open?vault=<name>&file=<path>`. Both values are URL-encoded in full,
    `/` included, as Obsidian's own links are; the `.md` is dropped, which Obsidian allows."""
    path = str(PurePosixPath(note_path))
    if path.endswith(".md"):
        path = path[:-3]
    return (f"obsidian://open?vault={urllib.parse.quote(vault.name, safe='')}"
            f"&file={urllib.parse.quote(path, safe='')}")


def cite(vault: Path, label: str, note_path: str) -> str:
    """`[Surname Year](obsidian://...)`, the exact citation the model copies.

    Square brackets in a surname would end the link text early, so they become parentheses.
    """
    text = label.replace("[", "(").replace("]", ")")
    return f"[{text}]({obsidian_link(vault, note_path)})"


def cites(conn: sqlite3.Connection, vault: Path, keys: Iterable[str]) -> Dict[str, str]:
    """Item key -> cite string for the extracted papers among `keys`; other keys are absent.

    The label is the hub tables' `Surname Year`: the first author's surname from
    the database's authors (Zotero creators), `Unknown` with none, and the year or `n.d.`. Two papers with
    one label stay distinct by their URL.
    """
    wanted = sorted({k for k in keys if isinstance(k, str)})
    if not wanted:
        return {}
    marks = ", ".join("?" * len(wanted))
    rows = conn.execute(
        f"SELECT p.item_key, p.note_path, p.year, "
        f"(SELECT a.last_name FROM authors a WHERE a.item_key = p.item_key ORDER BY a.position LIMIT 1) AS surname "
        f"FROM papers p WHERE p.item_key IN ({marks}) AND p.note_path IS NOT NULL", wanted).fetchall()
    out: Dict[str, str] = {}
    for r in rows:
        surname = (r["surname"] or "").strip() or "Unknown"
        year = r["year"] if r["year"] is not None else "n.d."
        out[r["item_key"]] = cite(vault, f"{surname} {year}", r["note_path"])
    return out


def read_vault_file(cfg: Config, rel: str) -> Optional[str]:
    """A note or hub by its vault-relative path, only when it resolves inside the vault; None when missing.

    Raises:
        Refusal: When the path leaves the vault, or the file is there but cannot be read (a folder, no
            permission, an iCloud placeholder that will not open): the path and the reason.
    """
    vault = cfg.vault_root.resolve()
    target = (cfg.vault_root / rel).resolve()
    if not target.is_relative_to(vault):
        raise Refusal(f"{rel} resolves outside the vault")
    try:
        return target.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        reason = exc.strerror if isinstance(exc, OSError) and exc.strerror else type(exc).__name__
        raise Refusal(f"{rel} cannot be read: {reason}") from None


def title_year(conn: sqlite3.Connection, snap: Snapshot, key: str, vault: Path) -> Dict[str, Any]:
    """Title, year and cite of a library item: the database for extracted papers, the snapshot for the rest,
    which have no note and so no cite."""
    row = conn.execute("SELECT title, year, note_path FROM papers WHERE item_key = ?", (key,)).fetchone()
    if row is not None:
        return {"title": row["title"], "year": row["year"], "extracted": True, "note_path": row["note_path"],
                "cite": cites(conn, vault, [key]).get(key)}
    item = snap.get(key) or {}
    return {"title": item.get("title"), "year": item.get("year"), "extracted": False, "note_path": None,
            "cite": None}
