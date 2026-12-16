"""`zotwise control`: what the Claude app and a chat use to see zotwise's state and start its actions.

    zotwise control help [ACTION|GROUP] [--json]     # what an action does, its warning, parameters, --help
    zotwise control status | actions | holds [--json]
    zotwise control jobs [--limit N] | log JOB [--lines N] [--json]
    zotwise control report weekly|discovery [--json] # the latest weekly or Sunday note
    zotwise control start ACTION [--param NAME=VALUE ...] [--allow-batch] [--yes] [--json]
    zotwise control stop JOB [--json]

Every command but start (with --yes) and stop only reads. Without --yes, start checks the action (parameters,
caps, locks, usage) and prints what it would run, exiting 0; with it, a short action runs and a long one starts as
a job whose log `control log` shows.
"""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO

from ..cli_args import command_parser, subcommand
from ..config import REPO_ROOT, Config, ConfigError, load_config
from ..console import alert, is_verbose, result, say
from . import jobs as jobs_mod
from . import status as status_mod
from .actions import ActionError, actions, find, group, groups
from .cli_tree import help_text
from .text import action_lines, actions_lines, holds_lines, job_lines, status_lines

__all__ = ["control_main"]

SUBCOMMANDS = ("help", "status", "actions", "jobs", "log", "holds", "report", "start", "stop")
LINES = {
    "help": "what an action (or group) does, its warning, its parameters and its command's --help; read only",
    "status": "one snapshot: locks, jobs, last runs, usage, corpus, holds, schedules, notes; read only",
    "actions": "every action the app can start, by group; read only",
    "jobs": "the control jobs, newest first; read only",
    "log": "the last lines of a control job's log; read only",
    "holds": "every hold and refusal, with the action that clears each; read only",
    "report": "the latest weekly or discovery note; read only",
    "start": "check an action and, with --yes, run it (a long one as a job)",
    "stop": "stop a running control job (SIGTERM to its process group)",
}


def _emit(obj: Any, out: TextIO) -> None:
    body = obj if isinstance(obj, dict) and "schema" in obj else {"schema": 1, "value": obj} \
        if not isinstance(obj, dict) else {"schema": 1, **obj}
    out.write(json.dumps(body, ensure_ascii=False, indent=2, default=str) + "\n")


def _lines(lines: List[str], out: TextIO) -> None:
    """Every line, the last also as the result: printed once normally, and the one line --quiet keeps."""
    for line in lines:
        say(line, out)
    if lines:
        result(lines[-1], out)


def _parser(sub: str, examples: List[str]) -> Any:
    p = command_parser(f"zotwise control {sub}", LINES[sub], examples)
    p.add_argument("--json", action="store_true", help="one JSON object, with its schema number (2 for status, 1 for the rest)")
    return p


def _script_help(words: List[str]) -> str:
    """A script's own --help (each script prints its usage for it and exits before doing anything)."""
    try:
        done = subprocess.run(["bash", str(REPO_ROOT / words[0]), "--help"], capture_output=True, text=True,
                              timeout=20, stdin=subprocess.DEVNULL, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.strip()


def _help(name: Optional[str], as_json: bool, out: TextIO) -> int:
    if name is None:
        if as_json:
            _emit({"groups": [g.__dict__ for g in groups()]}, out)
        else:
            _lines([f"{g.name}: {g.title}. {g.help}" for g in groups()]
                   + ["`zotwise control help ACTION` for one action; `zotwise control actions` lists them"], out)
        return 0
    g = group(name)
    if g is not None:
        mine = [a for a in actions() if a.group == g.name]
        if as_json:
            _emit({"group": g.__dict__, "actions": [a.describe() for a in mine]}, out)
        else:
            _lines([f"{g.name}: {g.title}", g.help, ""] + [f"  {a.name}: {a.line}" + (" (parked)" if a.parked else "") for a in mine],
                   out)
        return 0
    try:
        action = find(name)
    except ActionError as exc:
        alert(f"control help: {exc}", out)
        return 2
    text = help_text(list(action.words)) if action.program == "zotwise" else _script_help([action.program])
    if as_json:
        _emit({**action.describe(), "command_help": text}, out)
    else:
        _lines(action_lines(action, text), out)
    return 0


def _params(pairs: List[str]) -> Dict[str, Any]:
    """`NAME=VALUE` pairs; a name given more than once collects a list."""
    out: Dict[str, Any] = {}
    for pair in pairs:
        name, sep, value = pair.partition("=")
        if not sep or not name:
            raise ValueError(f"--param takes NAME=VALUE, not {pair!r}")
        if name in out:
            out[name] = (out[name] if isinstance(out[name], list) else [out[name]]) + [value]
        else:
            out[name] = value
    return out


def _start(cfg: Config, rest: List[str], out: TextIO) -> int:
    p = _parser("start", ["zotwise control start ingest.dry_run", "zotwise control start ingest --param limit=5"])
    p.add_argument("action", help="the action's name (`zotwise control actions` lists them)")
    p.add_argument("--param", action="append", default=[], metavar="NAME=VALUE",
                   help="one parameter; repeat it for more, or for several values of one")
    p.add_argument("--allow-batch", action="store_true",
                   help="let it use the Batch API (costs money); without it model work stays on the subscription")
    p.add_argument("--yes", action="store_true", help="run it; without it, only what would run is printed")
    p.add_argument("--foreground", action="store_true",
                   help="a read action or dry run only: run it to its end here and print its output, never as a job")
    args = p.parse_args(rest)
    try:
        given = _params(args.param)
    except ValueError as exc:
        p.error(str(exc))
    done = jobs_mod.start(cfg, args.action, given, "cli", allow_batch=args.allow_batch, execute=args.yes,
                          foreground=args.foreground)
    if args.json:
        _emit(done.as_dict(), out)
    elif done.outcome == "refused":
        alert(f"control start: {done.message}", out)
    else:
        lines: List[str] = [done.message]
        if done.outcome == "planned":
            warning = find(args.action).warning
            lines += [f"warning: {warning}"] if warning else []
        if done.outcome == "ran":
            lines = [x for x in (done.stdout.rstrip(), done.stderr.rstrip()) if x] + lines
        _lines(lines, out)
    if done.outcome in ("refused", "timed_out"):
        return 1
    return done.code if done.outcome == "ran" and done.code is not None else 0


def _report(cfg: Config, kind: str, as_json: bool, out: TextIO) -> int:
    notes = status_mod.notes(cfg)
    key = "weekly" if kind == "weekly" else "sunday"
    path = notes.get(key)
    if path is None:
        why = notes.get(f"{key}_state") or "no note yet"
        if as_json:
            _emit({"kind": kind, "path": None, "text": None, "why": why}, out)
        else:
            alert(f"control report: no {kind} note ({why})", out)
        return 1
    text = Path(path).read_text(encoding="utf-8", errors="replace")
    if as_json:
        _emit({"kind": kind, "path": path, "text": text}, out)
    else:
        out.write(text if text.endswith("\n") else text + "\n")
        _lines([f"({path})"], out)
    return 0


def control_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    sub = subcommand("zotwise control", "see zotwise's state and start its actions (for the Claude app and chat)",
                     SUBCOMMANDS, argv, ["zotwise control status", "zotwise control help ingest"])
    rest = argv[1:]
    if sub == "help":
        p = _parser("help", ["zotwise control help", "zotwise control help ingest.dry_run"])
        p.add_argument("name", nargs="?", help="an action or group; none lists the groups")
        args = p.parse_args(rest)
        return _help(args.name, args.json, out)
    if sub == "actions":
        p = _parser("actions", ["zotwise control actions", "zotwise control actions --json"])
        p.add_argument("--group", help="only this group's actions")
        p.add_argument("--chat", action="store_true", help="only those a chat may dry-run")
        args = p.parse_args(rest)
        listed = [a for a in actions() if (args.group is None or a.group == args.group) and (a.chat or not args.chat)]
        if args.json:
            _emit({"groups": [g.__dict__ for g in groups()], "actions": [a.describe() for a in listed]}, out)
        else:
            _lines(actions_lines(groups(), listed) + [f"{len(listed)} actions"], out)
        return 0
    parsed = _sub_args(sub, rest)
    try:
        cfg = load_config()
    except ConfigError as exc:
        alert(f"control {sub}: {exc}", out)
        return 1
    if sub == "start":
        return _start(cfg, rest, out)
    return _read(cfg, sub, parsed, out)


def _sub_args(sub: str, rest: List[str]) -> Any:
    """The parsed options of every read-only subcommand and of stop (start parses its own after the config)."""
    if sub == "start":
        return None
    examples = {"status": ["zotwise control status", "zotwise control status --json"],
                "jobs": ["zotwise control jobs", "zotwise control jobs --limit 5"],
                "log": ["zotwise control log 20261208T1502Z-ingest --lines 100"],
                "holds": ["zotwise control holds"], "report": ["zotwise control report weekly"],
                "stop": ["zotwise control stop 20261208T1502Z-ingest"]}
    p = _parser(sub, examples[sub])
    if sub == "jobs":
        p.add_argument("--limit", "-l", type=int, default=20, help="at most this many [20]")
    if sub in ("log", "stop"):
        p.add_argument("job", help="the job id (`zotwise control jobs` lists them)")
    if sub == "log":
        p.add_argument("--lines", type=int, default=50, help="the last this many lines [50]")
    if sub == "report":
        p.add_argument("kind", choices=["weekly", "discovery"], help="weekly, or discovery (the discovery run's note)")
    return p.parse_args(rest)


def _read(cfg: Config, sub: str, args: Any, out: TextIO) -> int:
    if sub == "status":
        snap = status_mod.snapshot(cfg)
        if args.json:
            _emit(snap, out)
            return 0
        # The meanings are long; the terminal shows them with -v, and the app and a chat read them from --json.
        if is_verbose():
            tail = ["", "what each field means:"] + [f"  {k}: {v}" for k, v in snap["describe"].items()]
        else:
            tail = ["(what each number means: -v, or the describe block of --json)"]
        _lines(status_lines(snap) + tail, out)
        return 0
    if sub == "holds":
        found = status_mod.holds(cfg)
        _emit(found, out) if args.json else _lines(holds_lines(found), out)
        return 0
    if sub == "jobs":
        rows = jobs_mod.jobs(cfg, args.limit)
        _emit({"jobs": rows}, out) if args.json else _lines(job_lines(rows), out)
        return 0
    if sub == "log":
        text = jobs_mod.job_log(cfg, args.job, args.lines)
        if text is None:
            alert(f"control log: no control job {args.job!r}", out)
            return 1
        _emit({"job": args.job, "lines": text.splitlines()}, out) if args.json else _lines(text.splitlines()
                                                                                            or ["(log empty)"], out)
        return 0
    if sub == "report":
        return _report(cfg, args.kind, args.json, out)
    done = jobs_mod.stop(cfg, args.job, "cli")
    if args.json:
        _emit(done.as_dict(), out)
    elif done.outcome == "refused":
        alert(f"control stop: {done.message}", out)
    else:
        _lines([done.message], out)
    return 1 if done.outcome == "refused" else 0
