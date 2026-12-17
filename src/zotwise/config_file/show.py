"""`zotwise config show`: every key of config.toml and of its template, with its value, the template's comment
for it, whether a placeholder is left on its line and doctor's verdict on it.

Each row also carries the value the code runs with (`in_force`, from the loaded config): for a key left out that
is the code's default, which is not always the template's value. `origin` says which: `config` or `default`.
`kind` tells current keys from moved ones (still read, as the key named in `moved_to`) and retired ones
(accepted, ignored).

Secrets are never shown: hf_token, openalex_api_key and s2_api_key read only "set" or "empty". The alerts
addresses (scholar_imap_user, scholar_imap_backlog_users and the keys of the address-keyed tables) are shown by
their account tags, as every other output names them.
"""

import json
import os
import re
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import EFFORTS, Config, ConfigError, account_tag, load_config
from ..discovery.triage.prices import PRICES
from ..doctor.checks import PLACEHOLDER
from .defaults import UNKNOWN, fallback_config, in_force, text_for
from .keys import ADDRESS_KEYS, ADDRESS_TABLES, MOVED, SECRET_KEYS, kind
from .scan import Scan, scan

__all__ = ["ADDRESS", "ADDRESS_KEYS", "ADDRESS_TABLES", "SECRET_KEYS", "hide_addresses", "masked", "render", "rows"]

# An address anywhere in a value (a mailbox folder may be named after one): shown by its account tag.
ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
# Folders whose verdict says whether this user may write in them (doctor also tries a file there).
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


def render(value: Any) -> str:
    """A value as one line shows it: text as it is, anything else as JSON."""
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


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


def _folder_verdict(folder: Path) -> str:
    """The folder exists and its permissions let this user write in it. Asked of the file system, never tried:
    `config show` is a read a chat may run, so it creates no probe file (doctor tries one)."""
    if not folder.is_dir():
        return f"fail: {folder} does not exist"
    if not os.access(folder, os.W_OK | os.X_OK):
        return f"fail: {folder} is not writable"
    return "ok"


# The loader names the key it refuses right after the file's path ("<path>: <key> ..."), or lists several after
# "unknown key(s)" or "missing, empty or non-string key(s):". Only those positions name a key: the rest is prose
# that may use a key's name as an ordinary word ("the step's own model and effort").
_LISTS = (re.compile(r"^unknown key\(s\) ([^;]*)"), re.compile(r"^missing, empty or non-string key\(s\): (.*)$"))
_LEAD = re.compile(r"^\[?([A-Za-z0-9_.]+)\]?")
# A table's own errors name the table and then the key: "[control] key must be ..." and "unknown key(s) in
# [control]: a, b". The key's row is `table.key`, so only it fails, not every row of the table.
_TABLE_LEAD = re.compile(r"^\[([A-Za-z0-9_.]+)\] ([A-Za-z0-9_]+)\b")
_TABLE_LIST = re.compile(r"^(?:or sub-table\(s\) )?in \[([A-Za-z0-9_.]+)\]: (.*)$")
# An old top-level key's bad value is named after the file's own name: "config.toml ask_five_hour_max must be".
_FILE_NAMED = re.compile(r"^config\.toml (?=[A-Za-z0-9_])")


def _error_keys(error: str) -> List[str]:
    """The keys a loader error is about, read from where the loader puts them."""
    rest = _FILE_NAMED.sub("", re.sub(r"^.*?\.toml: ", "", error, count=1), count=1)
    for pattern in _LISTS:
        listed = pattern.match(rest)
        if listed:
            names = [k.strip() for k in listed.group(1).split(",") if k.strip()]
            in_table = _TABLE_LIST.match(listed.group(1).strip())
            if in_table:
                return [f"{in_table.group(1)}.{k.strip()}" for k in in_table.group(2).split(",") if k.strip()]
            return names
    in_table_lead = _TABLE_LEAD.match(rest)
    if in_table_lead:
        return [f"{in_table_lead.group(1)}.{in_table_lead.group(2)}"]
    lead = _LEAD.match(rest)
    return [lead.group(1)] if lead else []


def _names(name: str, keys: List[str]) -> bool:
    """A row fails when the error is about it, or about a key inside its table, or about the table it sits in."""
    return any(k == name or k.startswith(name + ".") or name.startswith(k + ".") for k in keys)


def _verdict(name: str, present: bool, placeholder: bool, error: Optional[str], cfg: Optional[Config],
             key_kind: str) -> str:
    if key_kind == "moved" and not (error and _names(name, _error_keys(error))):
        # An old key is still read, so a value the loader refuses fails its row like any other.
        return f"warn: moved to {MOVED[name]}; still used as that until you move it"
    if key_kind == "retired":
        return "warn: retired and ignored, still accepted so an old config loads; the line can be removed"
    if key_kind == "unknown":
        return "fail: not a key of the template"
    if placeholder:
        return "fail: placeholder left"
    if error and _names(name, _error_keys(error)):
        return f"fail: {error}"
    if not present:
        return "default"
    if cfg is not None and name in FOLDERS:
        return _folder_verdict(getattr(cfg, name))
    return "ok"


def _in_force(name: str, present: bool, key_kind: str, cfg: Optional[Config]) -> Dict[str, Any]:
    """`origin`, `in_force` (masked as the value is), `in_force_text` and `off` for one key. A key left out is read
    from the loaded config (its default) or, when config.toml does not load, from a config of every default."""
    origin = "config" if present else "default"
    if key_kind == "retired":
        return {"origin": origin, "in_force": None, "in_force_text": "ignored", "off": False}
    target = MOVED.get(name, name)
    if key_kind == "unknown":
        value: Any = UNKNOWN
    elif cfg is None:
        value = UNKNOWN if present else in_force(fallback_config(), target)
    else:
        value = in_force(cfg, target)
    shown = value if value is UNKNOWN else masked(name, value)
    text, off = text_for(name, shown, render)
    if key_kind == "moved":
        text = f"{text} (as {target})"
    return {"origin": origin, "in_force": None if shown is UNKNOWN else shown, "in_force_text": text, "off": off}


def rows(config_path: Path, example_path: Path) -> Dict[str, Any]:
    """{"config": path, "exists", "error": the loader's message or None, "keys": [one row per key], "models" and
    "efforts": what a model list such as extract_refusal_models picks from}."""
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
    # The address-keyed tables are documented in the template's prose only (their keys are addresses, so no
    # example line can be uncommented), yet are keys like any other: listed even when absent, as their default.
    names += [t for t in sorted(ADDRESS_TABLES) if t not in names]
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
        key_kind = "current" if name in template_names and kind(name) == "unknown" else kind(name)
        out.append({"key": name, "set": present, "value": masked(name, value) if present else None,
                    "template_value": None if default is _MISSING or name in SECRET_KEYS else masked(name, default),
                    "comment": example.comment if example is not None else "",
                    "placeholder": placeholder,
                    "verdict": _verdict(name, present, placeholder, error, cfg, key_kind),
                    "kind": key_kind, "moved_to": MOVED.get(name),
                    **_in_force(name, present, key_kind, cfg),
                    # Secrets and addresses are edited by hand: a value typed on a command line stays in history.
                    # Moved and retired keys are not written at all.
                    "settable": key_kind == "current" and not (name in SECRET_KEYS or name in ADDRESS_KEYS
                                                               or name.split(".")[0] in ADDRESS_TABLES)})
    # The models zotwise has prices for are the ones it knows; a newer one is typed in by hand.
    return {"config": str(config_path), "exists": text is not None, "error": error, "keys": out,
            "models": list(PRICES), "efforts": list(EFFORTS)}
