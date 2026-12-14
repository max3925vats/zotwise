"""`zotwise discovery ticks import PATH --list NAME [--all-seen] [--dry-run]`: the owner's reading ticks, read
back from a Markdown checklist into `reading_ticks`.

A paper line starts `- [ ]` or `- [x]` (`[X]` too) and carries `` `#c<cand_id>` `` (an Obsidian completion date
may follow it). A `## ` heading opens a hub; its `` `#hub` `` box line says he went through the whole hub. Without
`--all-seen` a paper counts only when its hub's box is ticked: in an unfinished hub an unticked paper is unknown,
not "would not read". With `--all-seen` every paper line counts.

Ticks are kept apart from `labels`: turning them into labels would change the examples and the learned score
that today's triage sees. A list is replaced whole when its content changed, and left untouched when it is the
same, so importing a file twice changes nothing.
"""

import re
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, TextIO, Tuple

from ..console import alert, current, examples, result, say
from ..lock import DISCOVERY, run_locked
from .store import open_store, open_store_readonly, store_path

TABLE = """
CREATE TABLE IF NOT EXISTS reading_ticks (
    cand_id INTEGER,
    list TEXT,                    -- the tick file's list name, e.g. close-2026-12
    read INTEGER,                 -- 1 ticked (would read), 0 seen and not ticked
    imported_at TEXT,
    PRIMARY KEY (cand_id, list)
);
"""

_BOX = re.compile(r"^\s*- \[([ xX])\]")
_CAND = re.compile(r"`#c(\d+)`")
_HUB_BOX = "`#hub`"


def _last(text: str, out: Optional[TextIO]) -> None:
    """The command's result line: printed, and the console's result too (what --quiet keeps)."""
    con = current()
    if con is not None and con.quiet:
        result(text, out)
    else:
        say(text, out)


def ensure_table(conn: sqlite3.Connection) -> None:
    conn.executescript(TABLE)


@dataclass
class Parsed:
    """What one tick file says: cand_id -> read (1) or not (0), for the papers that count."""

    ticks: Dict[int, int] = field(default_factory=dict)
    unseen: int = 0                       # paper lines in a hub whose box is not ticked
    hubs: int = 0
    hubs_done: int = 0
    doubled: List[int] = field(default_factory=list)    # ids on more than one line with different boxes


def parse(text: str, all_seen: bool) -> Parsed:
    out = Parsed()
    # A hub's papers come before or after its box line; gather them per hub, then keep the finished hubs'.
    sections: List[Tuple[bool, List[Tuple[int, int]]]] = [(all_seen, [])]
    for line in text.splitlines():
        if line.startswith("## "):
            sections.append((all_seen, []))
            continue
        box = _BOX.match(line)
        if box is None:
            continue
        ticked = box.group(1) in "xX"
        if _HUB_BOX in line:
            out.hubs += 1
            out.hubs_done += ticked
            sections[-1] = (all_seen or ticked, sections[-1][1])
            continue
        cand = _CAND.search(line)
        if cand is not None:
            sections[-1][1].append((int(cand.group(1)), int(ticked)))
    for done, papers in sections:
        if not done:
            out.unseen += len(papers)
            continue
        for cid, read in papers:
            if cid in out.ticks and out.ticks[cid] != read:
                out.doubled.append(cid)
                read = max(read, out.ticks[cid])        # ticked anywhere means he would read it
            out.ticks[cid] = read
    return out


def stored(conn: sqlite3.Connection, name: str) -> Dict[int, int]:
    """The list as stored; empty before the first import made the table (a dry run never makes it)."""
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'reading_ticks'").fetchone() is None:
        return {}
    return {int(r[0]): int(r[1]) for r in conn.execute("SELECT cand_id, read FROM reading_ticks WHERE list = ?",
                                                       (name,))}


def unknown_ids(conn: sqlite3.Connection, ids: List[int]) -> List[int]:
    have = set()
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        have |= {int(r[0]) for r in conn.execute(
            f"SELECT cand_id FROM candidates WHERE cand_id IN ({', '.join('?' * len(chunk))})", chunk)}
    return [c for c in ids if c not in have]


def import_ticks(conn: sqlite3.Connection, path: Path, name: str, all_seen: bool, dry_run: bool,
                 out: Optional[TextIO], now: Optional[str] = None) -> int:
    """Reads the file into the list `name` (module docstring); 1 with one line when the file cannot be read or
    names a paper that is not a candidate."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        alert(f"ticks import: cannot read {path}: {exc}", out)
        return 1
    got = parse(text, all_seen)
    if not got.ticks:
        alert(f"ticks import: no paper in {path.name} counts as seen"
              + ("" if all_seen else " (no hub box ticked; --all-seen counts every paper)"), out)
        return 1
    missing = unknown_ids(conn, sorted(got.ticks))
    if missing:
        alert(f"ticks import: {len(missing)} id(s) in {path.name} are not candidates, nothing imported: "
              f"{examples([str(m) for m in missing])}", out)
        return 1
    read = sum(got.ticks.values())
    say(f"{name}: {len(got.ticks)} papers seen, {read} read, {len(got.ticks) - read} not read"
        + (f"; {got.hubs_done} of {got.hubs} hub boxes ticked, {got.unseen} papers in unfinished hubs left out"
           if got.hubs and not all_seen else ""), out)
    if got.doubled:
        alert(f"ticked on one line and not on another, counted as read: {len(got.doubled)} "
              f"({examples([str(d) for d in got.doubled])})", out)
    before = stored(conn, name)
    if before == got.ticks:
        _last(f"ticks import: {name} is already imported with the same ticks; nothing changed", out)
        return 0
    if dry_run:
        _last(f"ticks import --dry-run: would {'replace' if before else 'import'} {name} "
               f"({len(got.ticks)} papers, {read} read); nothing written", out)
        return 0
    ensure_table(conn)
    stamp = now or datetime.now(timezone.utc).isoformat()
    conn.execute("DELETE FROM reading_ticks WHERE list = ?", (name,))
    conn.executemany("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?,?,?,?)",
                     [(c, name, r, stamp) for c, r in sorted(got.ticks.items())])
    conn.commit()
    _last(f"ticks import: {name} {'replaced' if before else 'imported'}: {len(got.ticks)} papers, {read} read", out)
    return 0


def ticks_command(data_dir: Path, args: object, run_id: str, out: Optional[TextIO]) -> int:
    paths = list(getattr(args, "files", None) or [])
    name = getattr(args, "tick_list", None)
    if getattr(args, "what", None) != "import" or len(paths) != 1 or not name:
        alert("discovery ticks: give `ticks import PATH --list NAME [--all-seen] [--dry-run]`", out)
        return 2

    dry_run = bool(getattr(args, "dry_run", False))

    def body() -> int:
        # A dry run opens the store read-only, so it can neither create the store nor its table.
        conn = open_store_readonly(store_path(data_dir)) if dry_run else open_store(store_path(data_dir))
        if conn is None:
            alert("ticks import --dry-run: no discovery store yet; nothing to import into", out)
            return 1
        try:
            return import_ticks(conn, Path(paths[0]), str(name), bool(getattr(args, "all_seen", False)), dry_run, out)
        finally:
            conn.close()

    if dry_run:
        # No lock: it only reads, and SQLite lets a reader in while a writer works.
        return body()
    return run_locked(data_dir, (DISCOVERY,), f"discovery ticks import {run_id}", body, lambda m: alert(m, out))


__all__ = ["Parsed", "ensure_table", "import_ticks", "parse", "stored", "ticks_command"]
