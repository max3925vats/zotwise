"""`zotwise config show`: every key of config.toml and of its template, with its value, the template's comment
for it, whether a placeholder is left on its line and doctor's verdict on it.

Secrets are never shown: hf_token, openalex_api_key and s2_api_key read only "set" or "empty". The alerts
addresses (scholar_imap_user, scholar_imap_backlog_users and the keys of the address-keyed tables) are shown by
their account tags, as every other output names them.
"""

import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import KNOWN_KEYS, Config, ConfigError, account_tag, load_config
from ..doctor.checks import PLACEHOLDER, writable
from .scan import Scan, scan

__all__ = ["ADDRESS", "ADDRESS_KEYS", "ADDRESS_TABLES", "SECRET_KEYS", "hide_addresses", "masked", "rows"]

SECRET_KEYS = frozenset({"hf_token", "openalex_api_key", "s2_api_key"})
ADDRESS_KEYS = frozenset({"scholar_imap_user", "scholar_imap_backlog_users"})
ADDRESS_TABLES = frozenset({"scholar_imap_hosts", "scholar_imap_mailboxes"})
# An address anywhere in a value (a mailbox folder may be named after one): shown by its account tag.
ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Folders doctor checks for being writable.
FOLDERS = ("vault_root", "data_dir")


def hide_addresses(value: Any) -> Any:
    """The value with every address in it (in a string, a list or a table's keys and values) replaced by its
    account tag."""
    if isinstance(value, str):
        return ADDRESS.sub(lambda m: f"account {account_tag(m.group(0))}", value)
    if isinstance(value, list):
        return [hide_addresses(v) for v in value]
    if isinstance(value, dict):
        return {hide_addresses(k): hide_addresses(v) for k, v in value.items()}
    return value


def masked(name: str, value: Any) -> Any:
    """The value as output may show it."""
    return hide_addresses(_masked(name, value))


def _masked(name: str, value: Any) -> Any:
    if name in SECRET_KEYS:
        return "set" if value else "empty"
    if name in ADDRESS_KEYS:
        if isinstance(value, list):
            return [f"account {account_tag(v)}" for v in value if isinstance(v, str)]
        return f"account {account_tag(value)}" if isinstance(value, str) and value else ""
    if name in ADDRESS_TABLES and isinstance(value, dict):
        return {f"account {account_tag(k)}": v for k, v in value.items()}
    return value


_MISSING = object()


def _lookup(raw: Dict[str, Any], name: str) -> Any:
    node: Any = raw
    for part in name.split("."):
        if not isinstance(node, dict) or part not in node:
            return _MISSING
        node = node[part]
    return node


def _read(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def _verdict(name: str, present: bool, placeholder: bool, error: Optional[str], cfg: Optional[Config],
             known: bool) -> str:
    if not known:
        if name.split(".")[0] in KNOWN_KEYS:
            return "warn: a retired key, still read so an old config loads, and ignored; it can be removed"
        return "fail: not a key of the template"
    if placeholder:
        return "fail: placeholder left"
    if error and (f" {name} " in f" {error} " or f"{name}:" in error or f"{name} " in error):
        return f"fail: {error}"
    if not present:
        return "default"
    if cfg is not None and name in FOLDERS:
        check = writable(name, getattr(cfg, name))
        return check.status if check.status == "ok" else f"{check.status}: {check.detail}"
    return "ok"


def rows(config_path: Path, example_path: Path) -> Dict[str, Any]:
    """{"config": path, "exists", "error": the loader's message or None, "keys": [one row per key]}."""
    text, template = _read(config_path), _read(example_path) or ""
    mine: Scan = scan(text or "")
    theirs: Scan = scan(template)
    try:
        template_raw: Dict[str, Any] = tomllib.loads(template)
    except tomllib.TOMLDecodeError:
        template_raw = {}
    raw: Dict[str, Any] = {}
    error: Optional[str] = None
    cfg: Optional[Config] = None
    if text is None:
        error = f"{config_path} not found"
    else:
        try:
            raw = tomllib.loads(text)
            cfg = load_config(config_path)
        except tomllib.TOMLDecodeError as exc:
            error = f"not valid TOML: {exc}"
        except ConfigError as exc:
            error = str(exc)
    names: List[str] = []
    # A line commented out in config.toml is not a key of it.
    for entry in (*theirs.entries, *(e for e in mine.entries if not e.commented)):
        if entry.name not in names:
            names.append(entry.name)
    names += [t for t in sorted(ADDRESS_TABLES) if t in raw and t not in names]
    template_names = {e.name for e in theirs.entries} | set(ADDRESS_TABLES)
    out: List[Dict[str, Any]] = []
    lines = (text or "").splitlines()
    for name in names:
        value = _lookup(raw, name)
        present = value is not _MISSING
        line = mine.active(name)
        placeholder = line is not None and any(PLACEHOLDER.search(lines[i]) for i in range(line.first, line.last + 1)
                                               if not lines[i].lstrip().startswith("#"))
        example = theirs.example(name)
        default = _lookup(template_raw, name)
        out.append({"key": name, "set": present, "value": masked(name, value) if present else None,
                    "template_value": None if default is _MISSING or name in SECRET_KEYS else masked(name, default),
                    "comment": example.comment if example is not None else "",
                    "placeholder": placeholder,
                    "verdict": _verdict(name, present, placeholder, error, cfg, name in template_names),
                    # Secrets and addresses are edited by hand: a value typed on a command line stays in history.
                    "settable": not (name in SECRET_KEYS or name in ADDRESS_KEYS
                                     or name.split(".")[0] in ADDRESS_TABLES)})
    return {"config": str(config_path), "exists": text is not None, "error": error, "keys": out}
