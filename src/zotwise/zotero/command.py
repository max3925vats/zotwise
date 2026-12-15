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
from ..console import alert, current, say
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from .api import PAGE_SIZE, Fetch, InventoryUnstable, ZoteroUnreachable, http_fetch
from .inventory import build_inventory, previous_attachments
from .localwrite import (KEYCHAIN_SERVICE, LocalWriteError, Send, ZoteroNotAnswering, authorize, local_root,
                         urllib_send)
from .report import format_summary, summarize

logger = logging.getLogger(__name__)



def _write_json(path: Path, payload: Dict[str, Any]) -> None:
    """Atomic write so a crash never leaves a half-written report."""
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_inventory(cfg: Config, fetch: Fetch = http_fetch, page_size: int = PAGE_SIZE,
                  out: Optional[Any] = None) -> int:
    if not cfg.zotero_api or not cfg.zotero_data_dir:
        logger.error("config.toml needs zotero_api and zotero_data_dir (see config.example.toml)")
        return 1
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        # The library lock: nothing else writes inventory.json while an ingest runs.
        with locks(cfg.data_dir, (LIBRARY,), "zotero inventory", lambda m: say(m, out)):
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
