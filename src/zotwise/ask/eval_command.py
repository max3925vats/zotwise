"""`zotwise ask eval ...` and `zotwise ask eval report --name N`.

    zotwise ask eval --name N [--questions-file P] [--skill-dir D] [--only 1,2,19] [--model M] [--effort L]
                      [--workers N] [--five-hour-max PCT] [--weekly-max PCT] [--dry-run]
    zotwise ask eval report --name N
"""

import logging
import sys
from pathlib import Path
from typing import List, Optional, TextIO

from ..cli_args import Parser
from ..config import ConfigError, load_config
from ..console import alert, verbose_now
from ..run_options import add_model_options, add_session_options
from .eval_report import report_text
from .eval_run import Options, run_dir, run_eval
from .eval_set import EvalSetError
from .eval_store import REPORT_FILE

logger = logging.getLogger(__name__)


def short_report(text: str, path: Path) -> str:
    """The heading and the totals; the table and the per-question flags with --verbose, and always in the report
    file, whose path is given when it exists."""
    if verbose_now():
        return text
    lines = text.splitlines()
    totals = lines.index("## Totals") if "## Totals" in lines else len(lines)
    keep = [x for x in lines[:1] + lines[totals + 1:] if x.strip()]
    keep.append(f"Table and flags per question: {path}" if path.exists()
                 else "Table and flags per question: --verbose prints them")
    return "\n".join(keep) + "\n"


def _report(argv: List[str], out: TextIO) -> int:
    parser = Parser(prog="zotwise ask eval report",
                                     description="print the checks of one ask eval run (read only)")
    parser.add_argument("--name", required=True)
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    folder = run_dir(cfg, args.name)
    try:
        out.write(short_report(report_text(cfg, folder), folder / REPORT_FILE))
    except FileNotFoundError:
        alert(f"{folder} has no run.json: no ask eval run named {args.name}", out)
        return 1
    except EvalSetError as exc:
        alert(f"{exc}", out)
        return 1
    return 0


def ask_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    if argv[:2] == ["eval", "report"]:
        return _report(argv[2:], out)
    if argv[:1] == ["bench"]:
        from .bench.command import bench_main
        return bench_main(argv[1:], out)
    parser = Parser(prog="zotwise ask", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    ev = sub.add_parser("eval", help="ask the evaluation questions headless (subscription only)")
    ev.add_argument("--name", required=True, help="the run's name: data/ask_eval/<name>/ (never overwritten)")
    ev.add_argument("--questions-file", type=Path, help="default ask_eval_file in config.toml")
    ev.add_argument("--skill-dir", type=Path, help="default ask_skill_dir in config.toml")
    ev.add_argument("--only", metavar="IDS", help="question ids, such as 1,2,19 (a follow-up brings its question)")
    add_model_options(ev, "ask model")
    # --workers, --five-hour-max and --weekly-max, worded and checked as for the other model runs.
    add_session_options(ev)
    ev.add_argument("--dry-run", action="store_true", help="print each question's command; start nothing")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    opts = Options(name=args.name, questions_file=args.questions_file, skill_dir=args.skill_dir, only=args.only,
                   model=args.model, effort=args.effort, workers=args.workers, five_hour_max=args.five_hour_max,
                   weekly_max=args.weekly_max, dry_run=args.dry_run)
    return run_eval(cfg, opts, out)
