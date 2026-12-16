"""`zotwise config set KEY VALUE`: change one value of config.toml in place.

Only the key's own line (or lines, for a value over several) changes; every other line, comment and blank stays.
A key the file lacks is added under its table, with the comment the template has for it. The new text must parse
as TOML and load as a config before anything is written, and it is written only with --apply, after a copy of the
old file is kept as <data_dir>/config-backups/config.toml.bak-<UTC time>: the copy holds the keys, so it goes
where git ignores it, never beside config.toml in the repository.

Secrets and alerts addresses are never set here: a value typed on a command line is kept in the shell's history,
so those are edited in config.toml by hand.
"""

import difflib
import json
import os
import re
import shutil
import tomllib
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from ..cli_args import closest
from ..config import CONFIG_PATH, ConfigError, config_from_text, load_config
from ..discovery_schedule import too_close
from .keys import ADDRESS_KEYS, ADDRESS_TABLES, MOVED, RETIRED, SECRET_KEYS, settable
from .scan import Entry, Scan, scan, value_span
from .show import hide_addresses

__all__ = ["EditError", "Planned", "apply", "plan", "schedule_warning", "settable"]

class EditError(ValueError):
    """A refused edit, in one line."""


@dataclass(frozen=True)
class Planned:
    name: str
    old: str
    new: str
    added: bool

    def diff(self, path: Path) -> str:
        """The unified diff, with secret values and addresses hidden."""
        lines = difflib.unified_diff(self.old.splitlines(keepends=True), self.new.splitlines(keepends=True),
                                     fromfile=str(path), tofile=f"{path} (new)")
        return "".join(_hide(line) for line in lines)


def _hide(line: str) -> str:
    key = re.match(r"^([-+ ])\s*([A-Za-z0-9_]+)\s*=", line)
    if key and key.group(2) in SECRET_KEYS:
        return f"{key.group(1)}{key.group(2)} = <hidden>\n"
    return str(hide_addresses(line))


def _check_name(name: str) -> None:
    if name in SECRET_KEYS or name in ADDRESS_KEYS or name.split(".")[0] in ADDRESS_TABLES:
        raise EditError(f"{name} is not set from a command line (it would stay in the shell's history); "
                        "edit config.toml by hand")
    if name in MOVED:
        raise EditError(f"{name} has moved to {MOVED[name]}; set that instead (and remove {name})")
    if name in RETIRED:
        raise EditError(f"{name} is retired and ignored; it can be removed from config.toml")
    known = settable()
    if name not in known:
        near = closest(name, known)
        raise EditError(f"unknown key {name!r}" + (f"; did you mean {' or '.join(near)}?" if near else ""))


def literal(value: str) -> str:
    """The TOML for the value as typed: a number, true or false, an array or a quoted string is used as written;
    anything else is taken as a string and quoted."""
    if "\n" not in value:
        try:
            tomllib.loads(f"v = {value}")
            return value.strip()
        except tomllib.TOMLDecodeError:
            pass
    return json.dumps(value, ensure_ascii=False)


def _replace(lines: List[str], first: int, last: int, start_col: int, new_value: str) -> List[str]:
    """The key's lines with the new value, its inline comment kept at its column."""
    end, _, hash_col = value_span(lines, first, start_col)
    head = lines[first][:start_col].rstrip() + " "
    line = head + new_value
    if hash_col >= 0:
        comment = lines[end][hash_col:]
        line = line.ljust(hash_col) if len(line) < hash_col else line + "  "
        line += comment
    return lines[:first] + [line] + lines[last + 1:]


def _block(template: str, name: str, key: str, new_value: str) -> List[str]:
    """The new key's line, with the comment lines the template has above it and its inline comment."""
    t_lines = template.splitlines()
    entry = scan(template).example(name)
    if entry is None:
        return [f"{key} = {new_value}"]
    above = t_lines[entry.first - len(entry.above):entry.first]
    line = f"{key} = {new_value}" + (f"  # {entry.inline}" if entry.inline else "")
    return [*above, line]


def _commented_here(found: Scan, lines: List[str], name: str) -> Optional[Entry]:
    """The key's first commented-out example line in config.toml, when uncommenting it would put the key in its
    own table. A key commented under a commented-out header (`# [usage.triage]`) sits in the table above as far
    as TOML is concerned, so it is not one."""
    for entry in found.entries:
        if entry.name != name or not entry.commented:
            continue
        real = [t for t, at in found.headers if at < entry.first]
        if (real[-1] if real else "") == entry.table:
            return entry
        return None
    return None


def _uncomment(lines: List[str], entry: Entry, new_value: str) -> List[str]:
    """The lines with the commented example replaced by the key's live line in the same place, so it keeps the
    comment above it and its block. A commented value over several lines (`# key = [...` and `#   ...]`) is
    replaced whole, so no commented tail of the old value is left under the new line."""
    plain = [re.sub(r"^#\s?", "", line) if line.startswith("#") else line for line in lines]
    start = re.match(r"^\s*[A-Za-z0-9_]+\s*=", plain[entry.first])
    assert start is not None   # scan matched this line as a commented key
    end, _, hash_col = value_span(plain, entry.first, start.end())
    # Only the lines that were commented belong to the example; a value left open stops at the first live line.
    last = entry.first
    while last < end and lines[last + 1].startswith("#"):
        last += 1
    if _same_value(plain, entry.first, last, start.end(), hash_col, new_value):
        live = _replace(plain[:last + 1], entry.first, last, start.end(), new_value)[entry.first]
    else:
        # The template's inline comment describes its example value ("# or \"off\""); beside another value it
        # would mislead, so the live line goes without it.
        live = plain[entry.first][:start.end()].rstrip() + " " + new_value
    return lines[:entry.first] + [live] + lines[last + 1:]


def _same_value(plain: List[str], first: int, last: int, start_col: int, hash_col: int, new_value: str) -> bool:
    """Whether the commented example's value equals the new one, as TOML reads them."""
    rows = plain[first:last + 1]
    rows[0] = rows[0][start_col:]
    if hash_col >= 0:
        rows[-1] = rows[-1][:hash_col - (start_col if len(rows) == 1 else 0)]
    try:
        return tomllib.loads("v = " + "\n".join(rows))["v"] == tomllib.loads(f"v = {new_value}")["v"]
    except tomllib.TOMLDecodeError:
        return False


def plan(text: str, name: str, value: str, template: str) -> Planned:
    """The file as it would be after the edit.

    Raises:
        EditError: An unknown or refused key.
    """
    _check_name(name)
    table, _, key = name.rpartition(".")
    new_value = literal(value)
    lines = text.splitlines()
    found = scan(text)
    entry = found.active(name)
    if entry is not None:
        start = re.match(r"^\s*[A-Za-z0-9_]+\s*=", lines[entry.first])
        assert start is not None   # scan matched this line as a key
        new_lines = _replace(lines, entry.first, entry.last, start.end(), new_value)
        return Planned(name, text, "\n".join(new_lines) + "\n", False)
    example = _commented_here(found, lines, name)
    if example is not None:
        return Planned(name, text, "\n".join(_uncomment(lines, example, new_value)) + "\n", True)
    block = _block(template, name, key, new_value)
    headers = dict(found.headers)
    if not table:
        at = min(headers.values()) if headers else len(lines)
        # The comment written right above the first table describes that table: the key goes before it.
        while at > 0 and lines[at - 1].lstrip().startswith("#"):
            at -= 1
        new_lines = lines[:at] + block + ([""] if at < len(lines) else []) + lines[at:]
    elif table in headers:
        inside = [e.last for e in found.entries if e.table == table and not e.commented]
        at = (max(inside) if inside else headers[table]) + 1
        new_lines = lines[:at] + block + lines[at:]
    else:
        new_lines = lines + ([""] if lines and lines[-1].strip() else []) + [f"[{table}]"] + block
    return Planned(name, text, "\n".join(new_lines) + "\n", True)


def validate(new: str, config_path: Path) -> Optional[str]:
    """None when the new text parses and loads as a config, else why not. It is loaded from memory, as if it were
    config.toml: config.toml holds keys, so no copy of it is written anywhere."""
    try:
        tomllib.loads(new)
    except tomllib.TOMLDecodeError as exc:
        return f"the new file would not be valid TOML: {exc}"
    try:
        config_from_text(new, config_path)
    except ConfigError as exc:
        return str(exc).replace(str(config_path), config_path.name)
    return None


def schedule_warning(new: str, config_path: Path = CONFIG_PATH) -> Optional[str]:
    """The warning `zotwise doctor` gives when the weekly and discovery runs would start under 12 hours apart,
    for the new text (None when they would not, or it does not load). Loaded from memory, as `validate` is."""
    try:
        cfg = config_from_text(new, config_path)
    except ConfigError:
        return None
    return too_close(cfg.weekly_run, cfg.discovery_run)


def backup_dir(new: str, config_path: Path) -> Path:
    """`<data_dir>/config-backups` of the file as it is now, or, when it does not load, of the new text (which
    always does: `validate` refuses it otherwise). A relative data_dir is read against config.toml's folder, as
    every command reads it."""
    try:
        return load_config(config_path).data_dir / "config-backups"
    except ConfigError:
        data_dir = Path(str(tomllib.loads(new)["data_dir"])).expanduser()
        return (data_dir if data_dir.is_absolute() else config_path.parent / data_dir) / "config-backups"


def apply(planned: Planned, config_path: Path, backups: Path, now: Optional[datetime] = None) -> Path:
    """Keep a copy of the old file in `backups` (made when missing), then write the new one in its place. Returns
    the copy's path. A config.toml that is a link is written through to the file it points to."""
    target = config_path.resolve()
    stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
    backups.mkdir(parents=True, exist_ok=True)
    backup = backups / f"{config_path.name}.bak-{stamp}"
    # Two writes in one second (Settings switches clicked quickly) must not overwrite the first copy.
    counter = 1
    while backup.exists():
        counter += 1
        backup = backups / f"{config_path.name}.bak-{stamp}-{counter}"
    shutil.copy2(target, backup)
    tmp = target.with_name(f".{target.name}.tmp")
    tmp.write_text(planned.new, encoding="utf-8")
    shutil.copymode(target, tmp)
    os.replace(tmp, target)
    return backup
