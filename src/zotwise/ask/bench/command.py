"""`zotwise ask bench paperqa ...`: index, run, report and blind pairs.

    zotwise ask bench paperqa index [--dry-run]
    zotwise ask bench paperqa run --name N [--only 1,2,19] [--model M] [--summary-model M] [--effort L]
                                   [--fallback-model M[:L]|none] [--questions-file P] [--usd-total X] [--dry-run]
    zotwise ask bench paperqa report --name N [--against A,B]
    zotwise ask bench paperqa blind --name N --pick 2,6,9,12,14 [--against A,B]
"""

import logging
import sys
from pathlib import Path
from typing import List, Optional, TextIO

from ...cli_args import Parser
from ...config import ConfigError, load_config
from ...console import alert, run_console, run_id_for

logger = logging.getLogger(__name__)
AGAINST = "v1-012b,v1-012b-opus5"


def _parser() -> Parser:
    parser = Parser(prog="zotwise ask bench paperqa", description="PaperQA2 beside ask-library, same questions")
    sub = parser.add_subparsers(dest="action", required=True)
    ix = sub.add_parser("index", help="index the extracted papers' PDF text locally (no model calls)")
    ix.add_argument("--dry-run", "-n", action="store_true", help="the papers, missing PDFs and folders; build nothing")
    run = sub.add_parser("run", help="ask the questions on the API key, priced and capped")
    run.add_argument("--name", "-N", required=True, help="data/ask_eval/<name>/ (never overwritten)")
    run.add_argument("--only", metavar="IDS", help="question ids, such as 1,2,19 (19 brings 6)")
    run.add_argument("--model", "-m", help="answer and agent model (default claude-opus-5-5)")
    run.add_argument("--summary-model", help="evidence summary model (default: --model)")
    run.add_argument("--effort", "-e", help="effort for every role (default high)")
    run.add_argument("--fallback-model", help="re-run model for a refused question, as M or M:effort "
                                              "(default claude-opus-5:high; none turns it off)")
    run.add_argument("--questions-file", type=Path, help="default ask_eval_file in config.toml")
    run.add_argument("--usd-total", "-U", type=float, help="spend at most this, when below api_usd_cap_per_run")
    run.add_argument("--dry-run", "-n", action="store_true", help="settings, cap, ledger and order; start nothing")
    rep = sub.add_parser("report", help="write report.md for a run, beside ask-library's (read only)")
    rep.add_argument("--name", "-N", required=True)
    rep.add_argument("--against", default=AGAINST, help=f"ask eval runs to set beside it (default {AGAINST})")
    bl = sub.add_parser("blind", help="five answer pairs with the tools hidden, and the key apart")
    bl.add_argument("--name", "-N", required=True)
    bl.add_argument("--pick", required=True, help="question ids, such as 2,6,9,12,14")
    bl.add_argument("--against", default=AGAINST)
    return parser


def bench_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    if not argv or argv[0] != "paperqa":
        alert("usage: zotwise ask bench paperqa {index,run,report,blind} ...", out)
        return 2
    args = _parser().parse_args(argv[1:])
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    if args.action == "index":
        from .index import run_index
        with run_console(cfg.data_dir, run_id_for("pqa-index" + ("-dry-run" if args.dry_run else "")), out):
            return run_index(cfg, out, dry=args.dry_run)
    if args.action == "run":
        from .run import Options, run_bench
        opts = Options(name=args.name, only=args.only, model=args.model, summary_model=args.summary_model,
                       effort=args.effort, fallback=args.fallback_model, questions_file=args.questions_file,
                       usd_total=args.usd_total, dry_run=args.dry_run)
        with run_console(cfg.data_dir, run_id_for(f"pqa-run-{args.name}" + ("-dry-run" if args.dry_run else "")),
                         out):
            return run_bench(cfg, opts, out)
    if args.action == "report":
        from .report import report_command
        return report_command(cfg, args.name, args.against, out)
    from .blind import blind_command
    return blind_command(cfg, args.name, args.pick, args.against, out)
