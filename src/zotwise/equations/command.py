"""`zotwise equations fill [--dry-run] [--limit N] [--keys KEY ...] [--model M] [--effort L] [--redo]
[--no-render]` and `zotwise equations status`.

    zotwise equations fill --dry-run     # what is due, with page counts; writes nothing but its run log
    zotwise equations fill               # pages, sessions, checks, store, re-render; takes the library lock
    zotwise equations status             # null, due, stored by status and confidence, no page, no PDF, refused

`--parse-only` anywhere in a fill's arguments checks them with the same parser and exits 0, running nothing
(scripts/auto_run.sh checks a batch command this way before it waits or runs).
"""

import argparse
import logging
import sys
from collections import Counter
from typing import List, Optional, TextIO

from ..cli_args import Parser, no_options, subcommand
from ..config import Config, ConfigError, load_config
from ..console import alert
from ..refusal_fallback import models_for
from ..run_options import with_poll, add_fallback_option, add_model_options, add_route_options, add_session_options, route_options, \
    session_options
from .api_route import open_ids
from .due import DueError, no_snapshot_line, plan
from .report import stored_line
from .run import DEFAULT_LIMIT, FillOptions, run_fill, split_direct
from .store import read_current, read_refused

logger = logging.getLogger(__name__)
PARSE_ONLY = "--parse-only"


def run_status(cfg: Config, out: TextIO) -> int:
    """Reads only; no lock and no run log, like `summaries status`."""
    current = read_current(cfg.equations_path)
    try:
        p = plan(cfg, cfg.equations_model, current=current)
    except DueError as exc:
        alert(str(exc), out)
        return 1
    # Due as a run would send it: equations refused on this model before go straight to the first refusal model
    # when one is set, so they count too. Equations in an open batch wait for it, so a run would not send them.
    direct, _ = split_direct(cfg, p, models_for(cfg.equations_refusal_models))
    waiting = open_ids(cfg.data_dir)
    in_batch = [d for d in [*p.due, *direct] if d.eq.id in waiting]
    main = sum(1 for d in p.due if d.eq.id not in waiting)
    straight = sum(1 for d in direct if d.eq.id not in waiting)
    answered = [current.matching(e.item_key, e.position, e.extracted_at) for e in p.stored]
    by_status = Counter(f.status for f in answered if f is not None)
    by_conf = Counter(f.confidence for f in answered if f is not None and f.confidence)
    nulls = {(e.item_key, e.position, e.extracted_at) for e in p.nulls}
    marks = [m for m in read_refused(cfg.equations_path) if (m.item_key, m.position, m.extracted_at) in nulls
             and current.matching(m.item_key, m.position, m.extracted_at) is None]
    lines = [
        f"Equation fills store: {cfg.equations_path}" + ("" if cfg.equations_path.exists() else " (none yet)"),
        f"Null equations in the corpus: {len(p.nulls)} in {len({e.item_key for e in p.nulls})} papers",
        (f"Due: {main + straight} ({main} on {cfg.equations_model}, {straight} straight to the refusal fallback)"
         if straight else f"Due on {cfg.equations_model}: {main}"),
        *([f"In an open Batch API batch: {len(in_batch)}"] if in_batch else []),
        f"Stored for the current extraction: {sum(by_status.values())} ({stored_line(by_status, by_conf)})",
        f"No page: {len(p.no_page)}",
        f"No PDF: {len(p.no_pdf)}",
        *no_snapshot_line(p),
    ]
    if not marks:
        lines.append("Refused on a model: none")
    else:
        by_model = Counter(m.model for m in marks)
        lines.append(f"Refused on a model: {len({(m.item_key, m.position) for m in marks})} equations")
        for model, n in sorted(by_model.items()):
            keys = sorted({m.item_key for m in marks if m.model == model})
            lines.append(f"  on {model}: {n}; retry with another model: "
                         f"uv run zotwise equations fill --keys {' '.join(keys)} --model MODEL")
    out.write("\n".join(lines) + "\n")
    return 0


def _parser() -> argparse.ArgumentParser:
    parser = Parser(prog="zotwise equations fill", description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="list what is due and the page counts; write nothing but its run log")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT,
                        help=f"equations in one run (default {DEFAULT_LIMIT})")
    parser.add_argument("--keys", nargs="+", metavar="KEY", default=[],
                        help="only these items' null equations (refused marks do not hold them back)")
    add_model_options(parser, "equations model")
    add_session_options(parser)
    add_route_options(parser, "equations_route")
    add_fallback_option(parser, "equations_refusal_models")
    parser.add_argument("--redo", action="store_true",
                        help="with --keys: their stored answers other than transcribed are due again")
    parser.add_argument("--no-render", action="store_true",
                        help="skip the re-render at the end of this run; `zotwise all` renders the stored text")
    return parser


def equations_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    parse_only = PARSE_ONLY in argv
    argv = [a for a in argv if a != PARSE_ONLY]
    if argv[:1] == ["status"]:
        if parse_only:
            sys.stderr.write("zotwise equations status: not a batch command\n")
            return 1
        no_options("zotwise equations status", "null equations due and fills stored, read only", argv[1:],
                   ["zotwise equations status"])
        try:
            cfg = load_config()
        except ConfigError as exc:
            alert(str(exc), out)
            return 1
        return run_status(cfg, out)
    if argv[:1] != ["fill"]:
        subcommand("zotwise equations", "null equations transcribed from page images", ("fill", "status"), argv,
                   ["zotwise equations fill -n", "zotwise equations status"])
        return 2
    parser = _parser()
    args = parser.parse_args(argv[1:])
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.redo and not args.keys:
        parser.error("--redo goes with --keys")
    if parse_only:
        return 0
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    return run_fill(with_poll(cfg, args), FillOptions(args.dry_run, args.limit, tuple(args.keys), args.model, args.effort,
                                     args.redo, args.no_render, **session_options(args),
                                     **route_options(args), no_fallback=args.no_fallback), out=out)
