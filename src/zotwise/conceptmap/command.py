"""`zotwise map build | name | place | regroup | status`: the concept map.

build     group the hubs from scratch (user edits kept), save data/concept_map.yaml, name the new groups with the
          pinned map-concepts skill (one session; --no-name skips it) and write the map notes
name      name the unnamed machine groups; --machine names every machine group again (after a new skill version);
          --try N names the first N groups into a check file and changes nothing; --dry-run lists what it would send
place     place new hubs without a model and re-render the map notes (every render does this too)
regroup   write a regroup proposal (data/concept_map_proposal.md); --accept folds it in, --reject drops it
status    the map's counts
"""

import logging
import shutil
import sys
from typing import List, Optional, TextIO

from ..cli_args import Parser
from ..help_text import MODEL
from ..config import Config, ConfigError, load_config
from ..console import alert, result, run_console, run_id_for, say
from ..ingest.extract import Extractor, run_claude
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK, EXIT_UNREACHABLE
from ..refusal_fallback import header_line, models_for
from ..run_lines import result_line
from ..run_options import add_caps_options, add_fallback_option, add_model_options, override_lines
from .. import sessions
from ..sessions import thresholds_for
from . import regroup as rg
from .model import MapError
from .naming import MAP_SKILL_DIR, due, skill_missing
from .run import (NameOptions, build, corpus_inputs, name_and_save, name_groups, name_plan, place, render_map_notes,
                  try_names)
from .status import status_lines
from .store import load, save

logger = logging.getLogger(__name__)


def _options(cfg: Config, args: object) -> NameOptions:
    model = getattr(args, "model", None) or cfg.map_model
    effort = getattr(args, "effort", None) or cfg.map_effort
    rule = thresholds_for(cfg, "map", getattr(args, "five_hour_max", None), getattr(args, "weekly_max", None))
    # The naming session reads its timeout (session_timeout_minutes) from the process's session settings.
    sessions.configure(sessions.settings_for(cfg, "map", None, getattr(args, "five_hour_max", None),
                                             getattr(args, "weekly_max", None)))
    usage = None if rule.off else (lambda: rule.stop_reason(cfg.data_dir))
    return NameOptions(model, effort, models_for(cfg.map_refusal_models, getattr(args, "no_fallback", False)), usage)


def _parser() -> Parser:
    parser = Parser(prog="zotwise map", description="the concept map")
    sub = parser.add_subparsers(dest="action", required=True)
    b = sub.add_parser("build", help="group, name new groups" + MODEL)
    b.add_argument("--dry-run", action="store_true", help="group and print the counts; write nothing, no model")
    b.add_argument("--no-name", action="store_true", help="save the groups without naming them (no model)")
    n = sub.add_parser("name", help="name the groups" + MODEL)
    n.add_argument("--machine", action="store_true", help="name every machine group again (a new skill version)")
    n.add_argument("--try", dest="try_n", type=int, metavar="N",
                   help="name the first N groups into a check file; the map is not changed")
    n.add_argument("--dry-run", action="store_true",
                   help="list the groups a naming run would send; write nothing, no model")
    for p, what in ((b, "naming"), (n, "naming")):
        add_model_options(p, f"{what} model")
        add_fallback_option(p, "map_refusal_models")
        add_caps_options(p)
    pl = sub.add_parser("place", help="place new hubs without a model and re-render the map notes")
    pl.add_argument("--dry-run", action="store_true", help="print what would be placed; write nothing")
    r = sub.add_parser("regroup", help="propose a regroup; --accept or --reject it")
    choice = r.add_mutually_exclusive_group()
    choice.add_argument("--accept", action="store_true", help="fold the proposal into the map")
    choice.add_argument("--reject", action="store_true", help="drop the proposal")
    sub.add_parser("status", help="the map's counts")
    return parser


def map_main(argv: List[str], out: Optional[TextIO] = None, extractor: Extractor = run_claude) -> int:
    out = out or sys.stdout
    args = _parser().parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    if args.action == "status":
        try:
            say("\n".join(status_lines(cfg)), out)
        except MapError as exc:
            alert(str(exc), out)
            return 1
        return 0
    if (args.action == "name" and not args.dry_run and extractor is run_claude
            and shutil.which("claude") is None):
        # Naming starts a session: unreachable, as in every command that starts one (2), not an error.
        alert("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH", out)
        return EXIT_UNREACHABLE
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    name = f"map-{args.action}" + ("-dry-run" if getattr(args, "dry_run", False) else "")
    with run_console(cfg.data_dir, run_id_for(name), out):
        try:
            if getattr(args, "dry_run", False):
                # A dry run writes nothing, so it needs no lock and may look while another run holds it.
                return _run(cfg, args, out, extractor)
            with locks(cfg.data_dir, (LIBRARY,), f"map {args.action}", lambda m: say(m, out)):
                return _run(cfg, args, out, extractor)
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except MapError as exc:
            alert(str(exc), out)
            return 1


def _naming_ready(cfg: Config, args: object, out: TextIO) -> bool:
    missing = skill_missing(MAP_SKILL_DIR)
    if missing:
        alert(missing, out)
        return False
    for line in override_lines(getattr(args, "model", None), getattr(args, "effort", None), cfg.map_model,
                               cfg.map_effort):
        say(line, out)
    fallback = header_line(models_for(cfg.map_refusal_models, getattr(args, "no_fallback", False)))
    if not fallback.endswith(": off"):
        say(fallback, out)
    return True


def _run(cfg: Config, args: object, out: TextIO, extractor: Extractor) -> int:
    action = getattr(args, "action")
    if action == "regroup":
        # `--reject` only drops the proposal files, so it must not need the corpus database.
        return _regroup(cfg, args, out)
    inputs = corpus_inputs(cfg)
    if action == "build":
        dry = getattr(args, "dry_run")
        cmap, _, _ = build(cfg, inputs, out, dry_run=dry)
        if dry:
            say("DRY RUN: nothing written, no model started.", out)
            return 0
        code = 0
        todo = due(cmap)
        if todo and not getattr(args, "no_name") and extractor is run_claude and shutil.which("claude") is None:
            # The map is still built and its notes rendered; only the naming waits for `claude`.
            alert(f"{len(todo)} groups left unnamed: the `claude` command is not on PATH", out)
            code = EXIT_UNREACHABLE
        elif todo and not getattr(args, "no_name") and _naming_ready(cfg, args, out):
            code, named = name_groups(cfg, cmap, inputs, todo, out, _options(cfg, args), extractor, MAP_SKILL_DIR,
                                      list(cmap.unplaced))
            if named is not None:
                save(cfg.map_path, named)
                cmap = named
        elif todo:
            say(f"{len(todo)} groups left unnamed: `zotwise map name` names them.", out)
        # The result line is the last one --quiet keeps, so it comes once the notes are written.
        notes_code = render_map_notes(cfg, cmap, inputs, out)
        result(result_line(f"{len(cmap.groups)} groups, {len(cmap.unplaced)} unplaced", cfg.data_dir), out)
        return notes_code or code
    if action == "name":
        if not _naming_ready(cfg, args, out):
            return 1
        n = getattr(args, "try_n")
        if n is not None and n < 1:
            alert("--try needs at least 1 group", out)
            return 1
        if getattr(args, "dry_run"):
            return name_plan(cfg, inputs, out, _options(cfg, args), n, rename_machine=getattr(args, "machine"))
        if n is not None:
            return try_names(cfg, inputs, n, out, _options(cfg, args), extractor, MAP_SKILL_DIR)
        return name_and_save(cfg, inputs, out, _options(cfg, args), extractor, MAP_SKILL_DIR,
                             rename_machine=getattr(args, "machine"))
    return place(cfg, inputs, out, dry_run=getattr(args, "dry_run"))


def _regroup(cfg: Config, args: object, out: TextIO) -> int:
    old = load(cfg.map_path)
    if old is None:
        alert("No map yet: run `zotwise map build` first.", out)
        return 1
    if getattr(args, "reject"):
        gone = rg.clear(cfg.map_proposal_path)
        result(result_line(f"proposal dropped ({', '.join(gone) or 'there was none'}); map unchanged",
                           cfg.data_dir), out)
        return 0
    inputs = corpus_inputs(cfg)
    if getattr(args, "accept"):
        new, changes = rg.accept(old, inputs, cfg.map_proposal_path)
        save(cfg.map_path, new)
        rg.clear(cfg.map_proposal_path)
        c = rg.counts(changes)
        unnamed = len(due(new))
        if unnamed:
            say(f"{unnamed} groups have no name yet: `zotwise map name` names them.", out)
        notes_code = render_map_notes(cfg, new, inputs, out)
        result(result_line(f"regroup accepted: {c['new']} new groups, {c['retired']} retired, {c['moves']} hubs "
                           f"moved", cfg.data_dir), out)
        return notes_code
    _, changes = rg.propose(old, inputs, cfg.map_proposal_path)
    c = rg.counts(changes)
    result(result_line(f"proposal written to {cfg.map_proposal_path}: {c['new']} new groups, {c['retired']} "
                       f"retired, {c['splits']} splits, {c['merges']} merges, {c['moves']} hubs moved; map unchanged",
                       cfg.data_dir), out)
    return 0
