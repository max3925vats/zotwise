"""Doctor checks of the discovery settings that read the Zotero snapshot: the Reference collections, and the
collection ticked papers are added to, with Zotero's local writes and their key."""

import json
from datetime import datetime
from typing import Any, Dict, List

from ..config import Config
from ..discovery.reference import CollectionError, empty_collections, reference_keys
from ..ingest.collections import resolve
from ..zotero.localwrite import KEYCHAIN_SERVICE, LocalWriteError, local_root
from .checks import FAIL, OK, SKIPPED, WARN, Check, Probes

AUTHORIZE = "zotwise zotero authorize"
INVENTORY = "zotwise zotero inventory"


def _inventory(cfg: Config) -> Dict[str, Any]:
    """inventory.json as written by the last inventory refresh; empty when it cannot be read."""
    try:
        data = json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def reference(cfg: Config) -> List[Check]:
    """The setting, how many library papers it covers, and a warning for a listed collection that is empty."""
    names = cfg.discovery_reference_collections
    if not names:
        return [Check(OK, "reference", "discovery_reference_collections is empty: discovery learns from every "
                                       "library paper")]
    inventory = _inventory(cfg)
    items, collections = list(inventory.get("items") or []), list(inventory.get("collections") or [])
    if not items:
        return [Check(WARN, "reference", f"{', '.join(names)}: no Zotero snapshot to check them against "
                                         "(`zotwise zotero inventory` writes one)", "zotwise zotero inventory")]
    try:
        keys = reference_keys(names, collections, items)
        empty = empty_collections(names, collections, items)
    except CollectionError as exc:
        return [Check(FAIL, "reference", f"discovery_reference_collections: {exc}")]
    out = [Check(OK, "reference", f"{', '.join(names)}: {len(keys):,} of {len(items):,} library papers are "
                                  f"Reference papers, ignored by discovery{_snapshot_day(cfg)}")]
    out += [Check(WARN, "reference", f"Reference collection {n!r} holds no item") for n in empty]
    return out


def _snapshot_day(cfg: Config) -> str:
    """The line's "(Zotero snapshot of <day>)": the count is only as fresh as the last inventory."""
    try:
        at = (cfg.zotero_out_dir / "inventory.json").stat().st_mtime
    except OSError:
        return ""
    return f" (Zotero snapshot of {datetime.fromtimestamp(at).date().isoformat()})"


def _covered(names: Any, collections: List[Dict[str, Any]], key: str) -> bool:
    try:
        return key in resolve(list(names), collections)
    except CollectionError:
        return False


def add_collection(cfg: Config, p: Probes, offline: bool) -> List[Check]:
    """The add collection's place (inside a Reference collection it is an inbox: fine, and said so; inside
    scope_collections when that is set) and whether Zotero can take the writes."""
    name = cfg.discovery_add_collection
    if not name:
        return [Check(OK, "add ticked", "discovery_add_collection is empty: ticked papers are not added")]
    collections = list(_inventory(cfg).get("collections") or [])
    found = [c for c in collections if c.get("name") == name and c.get("key")]
    key = str(found[0]["key"]) if found else ""
    out = []
    if not collections:
        # Nothing to look it up in: say so, rather than pass over it as though it had been checked. The snapshot is
        # a file; Zotero itself is never asked here.
        out.append(Check(WARN, "add ticked", f"{name!r} not checked: no Zotero snapshot to look it up in "
                                             "(`zotwise zotero inventory` writes one, then this check can run)",
                         INVENTORY))
    elif not found:
        # Add-ticked creates a missing collection, so a typo here would quietly start a second one: say so.
        out.append(Check(OK, "add ticked", f'add collection "{name}" not found; add-ticked will create it'))
    if key and cfg.discovery_reference_collections and _covered(cfg.discovery_reference_collections,
                                                                collections, key):
        # A paper in any Reference collection is a Reference paper whatever else it is in, so adding it to a
        # second collection (Zotero's plain drag) is not enough: it has to leave the add collection.
        out.append(Check(OK, "add ticked", f"{name!r} is inside a Reference collection, an inbox: once a paper's "
                                           f"PDF arrives, move it out of {name!r} into a collection of your own "
                                           "and discovery learns from it (a paper in any Reference collection "
                                           "stays a Reference paper, whatever else it is in)"))
    if collections and cfg.scope_collections and not (key and _covered(cfg.scope_collections, collections, key)):
        out.append(Check(WARN, "add ticked", f"{name!r} is not inside scope_collections: ingest will not extract "
                                             "the papers added there"))
    out.append(_writes(cfg, p, offline))
    return out


def _writes(cfg: Config, p: Probes, offline: bool) -> Check:
    if offline:
        return Check(SKIPPED, "zotero writes", "not checked (--no-zotero)")
    try:
        # At the host and port of zotero_api, where the `zotero` check reads and every write goes.
        root = local_root(cfg.zotero_api)
    except LocalWriteError as exc:
        return Check(WARN, "zotero writes", f"not checked: {exc}")
    state = p.local_writes(root)
    if state == "down":
        return Check(WARN, "zotero writes", "not checked: Zotero's local API does not answer", "open -a Zotero")
    if state != "yes":
        return Check(WARN, "zotero writes", "this Zotero cannot take local writes, so ticked papers wait; update "
                                            "Zotero")
    if not p.is_macos:
        return Check(WARN, "zotero writes", "not macOS: the local API key is kept in the macOS Keychain")
    code, _ = p.run(["security", "find-generic-password", "-s", KEYCHAIN_SERVICE])
    if code != 0:
        return Check(WARN, "zotero writes", f"no local API key in the Keychain (service {KEYCHAIN_SERVICE}); "
                                            "ticked papers wait", AUTHORIZE)
    # Only the Keychain item's presence is read; no request is sent with the key, so one revoked in Zotero
    # still passes here.
    return Check(OK, "zotero writes", "Zotero takes local writes and a key is in the Keychain (not tried)")


__all__ = ["add_collection", "reference"]
