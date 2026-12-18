"""`zotwise zotero inventory`: read the library, write inventory.json, print a summary; and `zotwise zotero
authorize`: ask Zotero for a local API key (localwrite.py) and keep it in the Keychain.

The inventory writes only data/zotero/inventory.json. Nothing is written to Zotero, its storage folder, the
vault, or any other file under data/. If the API does not answer, nothing is written and the exit
code is 2. (lab_match.json, the one-time join of the lab's 0.5.2 records to Zotero items, served
the key migration and was retired with it.)
"""

import json
import logging
import subprocess
import os
from pathlib import Path
from typing import Any, Callable, Dict, Optional

from ..config import Config
from ..console import alert, current, run_console, run_id_for, say
from ..lock import LIBRARY, LockHeld, held_by, legacy_holder, lock_path, locks
from ..exit_codes import EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from .api import PAGE_SIZE, Fetch, InventoryUnstable, ZoteroUnreachable, current_version, http_fetch, probe_fetch
from .inventory import build_inventory, previous_attachments
from .localwrite import (KEYCHAIN_SERVICE, LocalWriteError, Send, ZoteroNotAnswering, authorize, local_root,
                         urllib_send)
from .report import format_summary, summarize

logger = logging.getLogger(__name__)



def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomic write: the whole file goes to a temp file beside it and is renamed into place, so a reader (the
    status, the app's refresh) sees the old snapshot or the new one, never part of one, and a crash leaves the old
    one whole. The temp name is fixed because every writer holds the library lock."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _snapshot_version(path: Path) -> Optional[int]:
    """The library version the snapshot was taken at; None when there is no readable snapshot."""
    try:
        version = json.loads(path.read_text(encoding="utf-8")).get("library_version")
    except (OSError, ValueError, AttributeError):
        return None
    return version if isinstance(version, int) else None


def _library_lock_held(cfg: Config) -> bool:
    return held_by(lock_path(cfg.data_dir, LIBRARY)) is not None or legacy_holder(cfg.data_dir) is not None


def run_if_changed(cfg: Config, fetch: Optional[Fetch] = None, probe: Optional[Fetch] = None,
                   out: Optional[Any] = None) -> int:
    """`zotwise zotero inventory --if-changed`, which the app runs before each refresh. It retakes the snapshot only
    when Zotero's library version differs from the snapshot's. Every reason not to (no config, Zotero not answering,
    the version unchanged, the library lock held) is quiet, exit 0, with no run log: a run holding the lock takes its
    own snapshot, and a closed Zotero is normal. It never opens Zotero. The retake itself keeps a run log as a plain
    `zotero inventory` does, and holds the lock as `zotero inventory --if-changed`."""
    if not cfg.zotero_api or not cfg.zotero_data_dir or _library_lock_held(cfg):
        return 0
    try:
        version = current_version(probe or probe_fetch, cfg.zotero_api)
    except ZoteroUnreachable:
        return 0
    if version == _snapshot_version(cfg.zotero_out_dir / "inventory.json"):
        return 0
    with run_console(cfg.data_dir, run_id_for("zotero-inventory")):
        # Its own holder words, so the app's Last line can pass over this background check.
        code = run_inventory(cfg, fetch or http_fetch, out=out, holder="zotero inventory --if-changed")
        # Zotero closing between the question and the read, or a run taking the lock in that moment (it takes its
        # own snapshot), are the same quiet cases as before the question.
        return 0 if code in (EXIT_UNREACHABLE, EXIT_LOCK) else code


def run_inventory(cfg: Config, fetch: Fetch = http_fetch, page_size: int = PAGE_SIZE,
                  out: Optional[Any] = None, holder: str = "zotero inventory") -> int:
    if not cfg.zotero_api or not cfg.zotero_data_dir:
        logger.error("config.toml needs zotero_api and zotero_data_dir (see config.example.toml)")
        return 1
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        # The library lock: nothing else writes inventory.json while an ingest runs.
        with locks(cfg.data_dir, (LIBRARY,), holder, lambda m: say(m, out)):
            return _inventory(cfg, fetch, page_size, out)
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def _inventory(cfg: Config, fetch: Fetch, page_size: int, out: Any) -> int:
    # The caller returns before this when either is unset, so neither is None here.
    assert cfg.zotero_api is not None and cfg.zotero_data_dir is not None
    say(f"zotero inventory: {cfg.zotero_api}", out)
    try:
        inventory = build_inventory(fetch, cfg.zotero_api, cfg.zotero_data_dir, page_size,
                                    previous_attachments(cfg.zotero_out_dir / "inventory.json"))
    except InventoryUnstable as exc:
        # Zotero answered, so this is not "unreachable": an error, exit 1, as ingest says it.
        alert(f"Zotero library read refused, nothing written: {exc}; run again", out)
        return EXIT_STOP
    except ZoteroUnreachable as exc:
        alert("Zotero local API unreachable: Zotero is not running, or 'Allow other applications "
            f"on this computer to communicate with Zotero' is off ({exc})", out)
        return EXIT_UNREACHABLE
    summary = summarize(inventory)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(cfg.zotero_out_dir / "inventory.json", inventory)
    con = current()
    say(format_summary(summary, verbose=con is None or con.verbose), out)
    return 0


def run_authorize(send: Optional[Send] = None, runner: Optional[Callable[..., Any]] = None,
                  zotero_api: Optional[str] = None) -> int:
    """`zotwise zotero authorize`: asks Zotero for a local API key (a dialog opens in Zotero) at the host and port
    of `zotero_api` and stores a lasting one in the Keychain, for discovery's ticked papers. The key is never
    shown."""
    say("Asking Zotero for a local API key: switch to Zotero and choose Always Allow in its dialog", None)
    try:
        stored = authorize(send or urllib_send, runner or subprocess.run, local_root(zotero_api))
    except ZoteroNotAnswering as exc:
        # Zotero unreachable is 2 in every command; open Zotero and run again.
        alert(f"zotero authorize: {exc}; open Zotero and run again", None)
        return EXIT_UNREACHABLE
    except LocalWriteError as exc:
        alert(f"zotero authorize: {exc}", None)
        return 1
    except subprocess.CalledProcessError:
        alert("zotero authorize: the Keychain did not take the key", None)
        return 1
    if not stored:
        alert("zotero authorize: Zotero allowed one write only (Allow); run again and choose Always Allow", None)
        return 1
    say(f"zotero authorize: key stored in the Keychain (service {KEYCHAIN_SERVICE})", None)
    return 0
