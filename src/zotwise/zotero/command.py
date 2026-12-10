"""`zotwise zotero inventory`: read the library, write inventory.json, print a summary.

Writes only data/zotero/inventory.json. Nothing is written to Zotero, its storage folder, the
vault, or any other file under data/. If the API does not answer, nothing is written and the exit
code is 2. (lab_match.json, the one-time join of the lab's 0.5.2 records to Zotero items, served
the key migration and was retired with it.)
"""

import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Optional

from ..config import Config
from ..console import current, say
from ..lock import LIBRARY, LockHeld, locks
from .api import PAGE_SIZE, Fetch, InventoryUnstable, ZoteroUnreachable, http_fetch
from .inventory import build_inventory, previous_attachments
from .report import format_summary, summarize

logger = logging.getLogger(__name__)

EXIT_UNREACHABLE = 2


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
        say(str(exc), out)
        return 1


def _inventory(cfg: Config, fetch: Fetch, page_size: int, out: Any) -> int:
    # The caller returns before this when either is unset, so neither is None here.
    assert cfg.zotero_api is not None and cfg.zotero_data_dir is not None
    say(f"zotero inventory: {cfg.zotero_api}", out)
    try:
        inventory = build_inventory(fetch, cfg.zotero_api, cfg.zotero_data_dir, page_size,
                                    previous_attachments(cfg.zotero_out_dir / "inventory.json"))
    except InventoryUnstable as exc:
        say(f"Zotero library read refused, nothing written: {exc}; run again", out)
        return EXIT_UNREACHABLE
    except ZoteroUnreachable as exc:
        say("Zotero local API unreachable: Zotero is not running, or 'Allow other applications "
            f"on this computer to communicate with Zotero' is off ({exc})", out)
        return EXIT_UNREACHABLE
    summary = summarize(inventory)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    _write_json(cfg.zotero_out_dir / "inventory.json", inventory)
    con = current()
    say(format_summary(summary, verbose=con is None or con.verbose), out)
    return 0
