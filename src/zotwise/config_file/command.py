"""`zotwise config show | set | init`.

    zotwise config show [--json]              # every key, its value, the template's comment, doctor's verdict
    zotwise config set KEY VALUE [--apply]    # the diff; --apply writes it after a backup copy
    zotwise config init                       # copy config.example.toml when there is no config.toml
"""

import json
import shutil
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from ..cli_args import command_parser, subcommand
from ..config import CONFIG_PATH, REPO_ROOT
from ..console import alert, result, say
from .edit import EditError, apply, backup_dir, plan, schedule_warning, validate
from .show import render, rows

__all__ = ["config_main"]

EXAMPLE_PATH = REPO_ROOT / "config.example.toml"
SHOW_LINE = "every key of config.toml and its template: value, comment, placeholder, doctor's verdict; read only"
SET_LINE = "change one value of config.toml in place; prints the diff, writes only with --apply"
INIT_LINE = "copy config.example.toml to config.toml when there is none"


def _end(text: str, out: TextIO) -> None:
    """The command's last line: printed, and the one --quiet keeps."""
    say(text, out)
    result(text, out)


def _json(obj: Dict[str, Any], out: TextIO) -> None:
    out.write(json.dumps({"schema": 1, **obj}, ensure_ascii=False, indent=2) + "\n")


def _line(row: Dict[str, Any]) -> str:
    """One key: a set value as written (and, when it is empty, what the code makes of it); a key left out shows
    the value the code uses, marked as the default."""
    if not row["set"]:
        verdict = "" if row["verdict"] == "default" else f"   [{row['verdict']}]"
        return f"  {row['key']} = {row['in_force_text']} (default){verdict}"
    value = render(row["value"])
    used = ""
    if row["value"] in ("", [], {}) and row["in_force"] not in (None, "", [], {}) and row["kind"] == "current":
        used = f" (in force: {row['in_force_text']})"
    return f"  {row['key']} = {value}{used}   [{row['verdict']}]"


def run_show(as_json: bool, out: TextIO, config_path: Path, example_path: Path) -> int:
    found = rows(config_path, example_path)
    if as_json:
        _json(found, out)
        return 0 if found["error"] is None else 1
    say(f"{found['config']}" + ("" if found["exists"] else " (not found; `zotwise config init` copies the template)"),
        out)
    if found["error"]:
        alert(f"config: {found['error']}", out)
    for row in found["keys"]:
        say(_line(row), out)
        if row["comment"]:
            say(f"      {row['comment'][:160]}", out)
    keys = found["keys"]
    bad = [r for r in keys if r["verdict"].startswith("fail")]
    moved, retired = (sum(r["kind"] == k for r in keys) for k in ("moved", "retired"))
    _end(f"config: {len(keys)} keys, {sum(r['set'] for r in keys)} set, {len(bad)} failing"
         + (f", {moved} moved (still used)" if moved else "") + (f", {retired} retired (ignored)" if retired else ""),
         out)
    return 0 if found["error"] is None else 1


def run_set(key: str, value: str, do_apply: bool, out: TextIO, config_path: Path, example_path: Path) -> int:
    try:
        text = config_path.read_text(encoding="utf-8")
    except OSError:
        alert(f"config set: {config_path} not found; `zotwise config init` copies the template", out)
        return 1
    try:
        template = example_path.read_text(encoding="utf-8")
    except OSError:
        template = ""
    try:
        planned = plan(text, key, value, template)
    except EditError as exc:
        alert(f"config set: {exc}", out)
        return 2
    if planned.new == planned.old:
        _end(f"config set: {key} already has that value; nothing to change", out)
        return 0
    why = validate(planned.new, config_path)
    if why is not None:
        alert(f"config set: refused, nothing written: {why}", out)
        return 1
    out.write(planned.diff(config_path))
    if key.split(".")[0] in ("weekly_run", "discovery_run"):
        close = schedule_warning(planned.new, config_path)
        if close:
            out.write(f"warning: {close}\n")
    if not do_apply:
        _end(f"config set: {key} {'added' if planned.added else 'changed'} in the diff above; nothing written "
               "(--apply writes it)", out)
        return 0
    backup = apply(planned, config_path, backup_dir(planned.new, config_path))
    _end(f"config set: {key} written; the old file is {backup} (it holds your keys, so do not share it)", out)
    return 0


def run_init(out: TextIO, config_path: Path, example_path: Path) -> int:
    if config_path.exists() or config_path.is_symlink():
        alert(f"config init: {config_path} exists; refused (edit it, or `zotwise config set`)", out)
        return 1
    shutil.copyfile(example_path, config_path)
    _end(f"config init: {config_path} written from {example_path.name}; set its paths, then `zotwise doctor`", out)
    return 0


def config_main(argv: List[str], out: Optional[TextIO] = None, config_path: Path = CONFIG_PATH,
                example_path: Path = EXAMPLE_PATH) -> int:
    out = out or sys.stdout
    sub = subcommand("zotwise config", "config.toml: show it, change one value, or start one from the template",
                     ("show", "set", "init"), argv, ["zotwise config show", "zotwise config set ingest_limit 10"])
    rest = argv[1:]
    if sub == "show":
        p = command_parser("zotwise config show", SHOW_LINE, ["zotwise config show", "zotwise config show --json"])
        p.add_argument("--json", action="store_true", help="one JSON object")
        return run_show(p.parse_args(rest).json, out, config_path, example_path)
    if sub == "set":
        p = command_parser("zotwise config set", SET_LINE,
                           ["zotwise config set ingest_limit 10", "zotwise config set usage.weekly_max 50 --apply"])
        p.add_argument("key", help="a key, or table.key for one in a table (weekly_run, discovery_run, usage, usage.TASK, control)")
        p.add_argument("value", help="the value: a number, true, false, an array, or text (quoted for you)")
        p.add_argument("--apply", action="store_true", help="write it, after keeping a copy of the old file")
        args = p.parse_args(rest)
        return run_set(args.key, args.value, args.apply, out, config_path, example_path)
    command_parser("zotwise config init", INIT_LINE, ["zotwise config init"]).parse_args(rest)
    return run_init(out, config_path, example_path)
