"""Running the tick step: inside a real discovery run, and as `zotwise discovery add-ticked [--dry-run]`.

`add-ticked --list NAME` adds instead the papers ticked in a reading-tick list (`discovery ticks import`, the
`reading_ticks` rows of that list marked read): it says how many it would add and how many are in Zotero already,
and asks before adding (`--yes` skips the question). Papers already in Zotero are skipped as for note ticks.

A dry run reads the last Zotero snapshot and writes nothing. Otherwise the command opens Zotero the way the scheduled scripts do (once, then waits up to two minutes for its local API),
takes the library and discovery locks (it writes Zotero, the inventory, the store and the notes), reads the
inventory afresh and handles the ticks. A real discovery run calls `ticks_step` itself, under its own locks,
right after its own inventory read.
"""

import json
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, List, Mapping, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, say
from ...lock import BOTH, DISCOVERY, LIBRARY, LockHeld, locks
from ...exit_codes import EXIT_LOCK
from ...net.http import JsonClient
from ...net.services import crossref_client
from ...zotero.api import Fetch
from ...zotero.localwrite import (LOCAL_ROOT, LocalWriteError, LocalWriter, Send, ZoteroNotAnswering, local_root,
                                  server_id, urllib_send, writer)
from .. import sunday
from ..backlog_index import refresh_indexes
from ..reference import CollectionError, from_inventory
from ..store import mark_in_library, open_store, open_store_readonly, store_path
from .command import AddResult, add_ticked
from .ticks import Tick

ZOTERO_WAIT_S = 120
ZOTERO_POLL_S = 10
LOCK_POLL_S = 60          # --lock-wait: how often a held lock is looked at again


def open_zotero() -> None:
    subprocess.run(["open", "-a", "Zotero"], capture_output=True, check=False)


@dataclass
class Deps:
    """What reaches outside: Zotero's local API, the Keychain, the app, the clock and Crossref. Tests pass fakes."""

    send: Send = urllib_send
    runner: Callable[..., Any] = subprocess.run
    opener: Callable[[], None] = open_zotero
    sleep: Callable[[float], None] = time.sleep
    fetch: Optional[Fetch] = None
    crossref: Optional[JsonClient] = None
    today: Callable[[], date] = date.today
    ask: Callable[[str], bool] = lambda question: _ask(question)


def _ask(question: str) -> bool:
    """A yes from the terminal; never a yes without one (a scheduled or piped run)."""
    if not sys.stdin.isatty():
        return False
    try:
        return input(question).strip().lower() in ("y", "yes")
    except EOFError:
        return False


def ensure_zotero(deps: Deps, out: Optional[TextIO], root: str = LOCAL_ROOT) -> bool:
    """Whether Zotero's local API answers at `root` (local_root of zotero_api), opening Zotero once and waiting for
    it when it does not."""
    try:
        server_id(deps.send, root)
        return True
    except ZoteroNotAnswering:
        pass
    say("Zotero's local API does not answer; opening Zotero and waiting up to 2 minutes", out)
    deps.opener()
    waited = 0
    while waited < ZOTERO_WAIT_S:
        deps.sleep(ZOTERO_POLL_S)
        waited += ZOTERO_POLL_S
        try:
            server_id(deps.send, root)
            return True
        except ZoteroNotAnswering:
            continue
    return False


def _collections(cfg: Config) -> List[Mapping[str, Any]]:
    try:
        inventory = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
        return list(inventory.get("collections") or [])
    except (OSError, ValueError, AttributeError):
        return []


def list_ticks(conn: Any, name: str) -> List[Tick]:
    """The papers marked read in a reading-tick list, as ticks with no note line."""
    try:
        rows = conn.execute("SELECT cand_id FROM reading_ticks WHERE list = ? AND read = 1 ORDER BY cand_id",
                            (name,)).fetchall()
    except sqlite3.OperationalError:
        return []           # no reading ticks imported yet
    return [Tick(int(r[0]), Path(f"list {name}"), -1) for r in rows]


def ticks_step(cfg: Config, items: Sequence[Mapping[str, Any]], out: Optional[TextIO], deps: Deps,
               dry_run: bool = False, tick_list: Optional[str] = None) -> AddResult:
    """The ticks against the inventory just read (its collections from inventory.json). A dry run opens the store
    read-only: it neither migrates nor writes it, and so needs no lock."""
    conn = open_store_readonly(store_path(cfg.data_dir)) if dry_run else open_store(store_path(cfg.data_dir))
    if conn is None:
        say("Ticked papers: no discovery store yet", out)
        return AddResult()
    try:
        def make_writer() -> LocalWriter:
            # At the host and port of zotero_api, as every read goes; one off this machine is refused here.
            return writer(deps.send, deps.runner, local_root(cfg.zotero_api))
        crossref = deps.crossref if deps.crossref is not None else crossref_client(cfg.crossref_mailto)
        if tick_list is None:
            result = add_ticked(cfg, conn, items, _collections(cfg), make_writer, crossref, deps.today(), out,
                                dry_run)
        else:
            ticks = list_ticks(conn, tick_list)
            say(f"Reading list {tick_list}: {len(ticks)} papers ticked", out)
            result = add_ticked(cfg, conn, items, _collections(cfg), make_writer, crossref, deps.today(), out,
                                dry_run, ticks=ticks, source=f"reading list {tick_list}")
        if not dry_run and cfg.discovery_add_collection:
            # A paper saved with the Connector since the last sync is in the library just read, so not unticked.
            mark_in_library(conn, [dict(i) for i in items])
            refresh_indexes(cfg, conn, datetime.now(timezone.utc))
        return result
    finally:
        conn.close()


@contextmanager
def _both_locks(cfg: Config, holder: str, out: Optional[TextIO], deps: Deps,
                minutes: Optional[int]) -> Iterator[None]:
    """The library lock, then the discovery lock. `minutes` None stops at once on a held one; otherwise the two are
    waited for within that many minutes in all, so a second wait gets only what the first left.

    Raises:
        LockHeld: a lock is held (after the wait, when there is one).
    """
    def notify(message: str) -> None:
        say(message, out)
    if minutes is None:
        with locks(cfg.data_dir, BOTH, holder, notify):
            yield
        return
    left = minutes * 60

    def nap(seconds: float) -> None:
        nonlocal left
        deps.sleep(seconds)
        left -= int(seconds)
    with locks(cfg.data_dir, (LIBRARY,), holder, notify, wait=left, poll=LOCK_POLL_S, sleep=nap):
        with locks(cfg.data_dir, (DISCOVERY,), holder, notify, wait=max(left, 0), poll=LOCK_POLL_S, sleep=nap):
            yield


def add_ticked_command(cfg: Config, dry_run: bool, run_id: str, out: Optional[TextIO], deps: Deps,
                       tick_list: Optional[str] = None, yes: bool = False, lock_wait: Optional[int] = None) -> int:
    """`zotwise discovery add-ticked [--list NAME [--yes]] [--lock-wait MINUTES] [--dry-run]`."""
    if not cfg.discovery_add_collection:
        say("Ticked papers: off (discovery_add_collection is empty)", out)
        return 0
    if dry_run:
        # From the last snapshot: Zotero need not be open, and nothing is written.
        return 0 if _dry(cfg, out, deps, tick_list) is not None else 1
    if tick_list is not None and not yes:
        # The count first, from the last snapshot, then the question; none when the count has nothing to add.
        counted = _dry(cfg, out, deps, tick_list)
        if counted is None:
            return 1
        if not counted.waiting:
            say("Nothing to add", out)
            return 0
        if not deps.ask(f'Add them to the Zotero collection "{cfg.discovery_add_collection}"? [y/N] '):
            say("Nothing added", out)
            return 0
    try:
        root = local_root(cfg.zotero_api)
    except LocalWriteError as exc:
        alert(f"Ticked papers: {exc}; the ticks wait", out)
        return 1
    if not ensure_zotero(deps, out, root):
        alert("Zotero not running (its local API did not answer 2 minutes after opening it); the ticks wait", out)
        return sunday.EXIT_ZOTERO
    try:
        with _both_locks(cfg, f"discovery add-ticked {run_id}", out, deps, lock_wait):
            try:
                items = sunday.refresh_inventory(cfg, deps.fetch)
            except sunday.InventoryError as exc:
                alert(str(exc), out)
                return exc.code
            result = ticks_step(cfg, items, out, deps, dry_run, tick_list)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    return 1 if result.waiting and not dry_run else 0


def _dry(cfg: Config, out: Optional[TextIO], deps: Deps, tick_list: Optional[str] = None) -> Optional[AddResult]:
    """The dry run from the last snapshot; its result (`waiting`: the papers a real run would add), or None when
    there is no readable snapshot."""
    try:
        inventory = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
        items = from_inventory(cfg.discovery_reference_collections, inventory)
    except (OSError, ValueError, AttributeError, CollectionError) as exc:
        alert(f"No readable Zotero snapshot (run `zotwise zotero inventory`): {exc}", out)
        return None
    return ticks_step(cfg, items, out, deps, dry_run=True, tick_list=tick_list)


__all__ = ["Deps", "add_ticked_command", "ensure_zotero", "list_ticks", "open_zotero", "ticks_step"]
