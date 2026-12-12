"""Running the tick step: inside a real discovery run, and as `zotwise discovery add-ticked [--dry-run]`.

A dry run reads the last Zotero snapshot and writes nothing. Otherwise the command opens Zotero the way the scheduled scripts do (once, then waits up to two minutes for its local API),
takes the library and discovery locks (it writes Zotero, the inventory, the store and the notes), reads the
inventory afresh and handles the ticks. A real discovery run calls `ticks_step` itself, under its own locks,
right after its own inventory read.
"""

import json
import subprocess
import time
from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, List, Mapping, Optional, Sequence, TextIO

from ...config import Config
from ...console import alert, say
from ...lock import BOTH, LockHeld, locks
from ...net.http import JsonClient
from ...net.services import crossref_client
from ...zotero.api import Fetch
from ...zotero.localwrite import LocalWriter, Send, ZoteroNotAnswering, server_id, urllib_send, writer
from .. import sunday
from ..reference import CollectionError, from_inventory
from ..store import open_store, open_store_readonly, store_path
from .command import AddResult, add_ticked

ZOTERO_WAIT_S = 120
ZOTERO_POLL_S = 10
EXIT_LOCK = 3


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


def ensure_zotero(deps: Deps, out: Optional[TextIO]) -> bool:
    """Whether Zotero's local API answers, opening Zotero once and waiting for it when it does not."""
    try:
        server_id(deps.send)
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
            server_id(deps.send)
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


def ticks_step(cfg: Config, items: Sequence[Mapping[str, Any]], out: Optional[TextIO], deps: Deps,
               dry_run: bool = False) -> AddResult:
    """The ticks against the inventory just read (its collections from inventory.json). A dry run opens the store
    read-only: it neither migrates nor writes it, and so needs no lock."""
    conn = open_store_readonly(store_path(cfg.data_dir)) if dry_run else open_store(store_path(cfg.data_dir))
    if conn is None:
        say("Ticked papers: no discovery store yet", out)
        return AddResult()
    try:
        def make_writer() -> LocalWriter:
            return writer(deps.send, deps.runner)
        crossref = deps.crossref if deps.crossref is not None else crossref_client(cfg.crossref_mailto)
        return add_ticked(cfg, conn, items, _collections(cfg), make_writer, crossref, deps.today(), out, dry_run)
    finally:
        conn.close()


def add_ticked_command(cfg: Config, dry_run: bool, run_id: str, out: Optional[TextIO], deps: Deps) -> int:
    """`zotwise discovery add-ticked [--dry-run]`."""
    if not cfg.discovery_add_collection:
        say("Ticked papers: off (discovery_add_collection is empty)", out)
        return 0
    if dry_run:
        # From the last snapshot: Zotero need not be open, and nothing is written.
        return _dry(cfg, out, deps)
    if not ensure_zotero(deps, out):
        alert("Zotero not running (its local API did not answer 2 minutes after opening it); the ticks wait", out)
        return sunday.EXIT_ZOTERO
    try:
        with locks(cfg.data_dir, BOTH, f"discovery add-ticked {run_id}", lambda m: say(m, out)):
            try:
                items = sunday.refresh_inventory(cfg, deps.fetch)
            except sunday.InventoryError as exc:
                alert(str(exc), out)
                return sunday.EXIT_ZOTERO
            result = ticks_step(cfg, items, out, deps, dry_run)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK
    return 1 if result.waiting and not dry_run else 0


def _dry(cfg: Config, out: Optional[TextIO], deps: Deps) -> int:
    try:
        inventory = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
        items = from_inventory(cfg.discovery_reference_collections, inventory)
    except (OSError, ValueError, AttributeError, CollectionError) as exc:
        alert(f"No readable Zotero snapshot (run `zotwise zotero inventory`): {exc}", out)
        return 1
    ticks_step(cfg, items, out, deps, dry_run=True)
    return 0


__all__ = ["Deps", "add_ticked_command", "ensure_zotero", "open_zotero", "ticks_step"]
