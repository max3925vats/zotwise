"""`zotwise consolidate [--dry-run] [--model M] [--effort L]` and `zotwise merges review | accept ID ... | reject ID ... | revert RUN_ID`.
Every command that changes a merges file takes the library lock."""

import logging
import sys
from typing import Callable, List, Optional, TextIO

from ..cli_args import Parser
from ..config import ConfigError, load_config
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..console import alert, run_console, run_id_for, say
from ..run_options import add_caps_options, add_fallback_option, add_model_options
from .apply import accept, reject, revert, review
from .run import run_consolidate
from .store import StoreError

logger = logging.getLogger(__name__)


def consolidate_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    parser = Parser(prog="zotwise consolidate", description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="build the inputs, print their size and one Batch API request's; write nothing but its run log")
    add_model_options(parser, "consolidate model")
    add_fallback_option(parser, "consolidate_refusal_models")
    add_caps_options(parser)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    return run_consolidate(cfg, dry_run=args.dry_run, out=out, model=args.model, effort=args.effort,
                           no_fallback=args.no_fallback, five_hour_max=args.five_hour_max,
                           weekly_max=args.weekly_max)


def merges_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    parser = Parser(prog="zotwise merges", description="the pass 2 pending list")
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("review", help="print the pending list")
    for name in ("accept", "reject"):
        sub.add_parser(name, help=f"{name} pending entries by id").add_argument("ids", nargs="+", metavar="ID")
    sub.add_parser("revert", help="take one run's applied and pending entries back out").add_argument("run_id", metavar="RUN_ID")
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    if args.action == "review":
        # Only reading the pending list can fail here; the changing actions are guarded below, under the lock.
        try:
            return review(cfg, out)
        except StoreError as exc:
            alert(str(exc), out)
            return 1
    act: Callable[[], int] = {
        "accept": lambda: accept(cfg, args.ids, out), "reject": lambda: reject(cfg, args.ids, out),
        "revert": lambda: revert(cfg, args.run_id, out)}[args.action]
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    # A change to a merges file is a run, with its full log.
    with run_console(cfg.data_dir, run_id_for(f"merges-{args.action}"), out):
        try:
            with locks(cfg.data_dir, (LIBRARY,), f"merges {args.action}", lambda m: say(m, out)):
                return act()
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK
        except StoreError as exc:
            alert(str(exc), out)
            return 1
