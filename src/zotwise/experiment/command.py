"""`zotwise experiment run` and `zotwise experiment report`, and the experiment commands of the later passes.

    zotwise experiment run --name NAME (--items KEY ... | --collection NAME ...) --repeats N
                            [--model MODEL] [--effort LEVEL] [--skill-dir PATH] [--input pdf|md|mixed] [--dry-run]
    zotwise experiment api --name NAME (--items KEY ... | --collection NAME ...) [--input pdf|md|mixed]
                            [--skill-dir PATH] [--model M] [--effort L] [--usd-total X] [--direct] [--dry-run]
    zotwise experiment report --name NAME
    zotwise experiment consolidate --name NAME --repeats N [--skill-dir PATH] [--model M] [--effort L]
    zotwise experiment consolidate --name NAME [--repeats N] --dry-run   (one Batch API request's size, the
                            sessions a run would start, its caps; runs nothing)
    zotwise experiment consolidate --name NAME --report-only
    zotwise experiment summaries --name NAME --concepts NAME ... [--repeats N] [--skill-dir PATH] [--model M]
                                  [--effort L] [--route subscription|batch_api] [--dry-run]
    zotwise experiment summaries --name NAME --report-only
    zotwise experiment equations --name NAME --keys KEY ... [--repeats N] [--skill-dir PATH] [--model M]
                                  [--effort L] [--reference FILE] [--route subscription|batch_api] [--dry-run]
"""

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional, TextIO

from .. import sessions
from ..cli_args import Parser
from ..config import EFFORTS, Config, ConfigError, load_config
from ..console import run_console, run_id_for
from ..ingest.input_modes import INPUT_MODES, PDF
from ..run_options import add_caps_options, add_poll_option, add_session_options, session_options, with_poll
from .consolidate import ConsolidateOptions, report_only, run_consolidate_experiment
from .api import ApiOptions, run_api
from .report import run_report
from .run import RunOptions, run_experiment
from .equations import EquationsOptions, run_equations_experiment
from .summaries import SummariesOptions, report_only as summaries_report_only, run_summaries_experiment

logger = logging.getLogger(__name__)


def experiment_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    parser = Parser(prog="zotwise experiment", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="action", required=True)
    run = sub.add_parser("run", help="repeated extractions into <data_dir>/experiments/<NAME>/")
    run.add_argument("--name", required=True, help="the experiment's folder name")
    pick = run.add_mutually_exclusive_group(required=True)
    pick.add_argument("--items", nargs="+", metavar="KEY", help="these item keys, in this order")
    pick.add_argument("--collection", action="append", metavar="NAME",
                      help="items in this Zotero collection or its sub-collections (repeatable)")
    run.add_argument("--repeats", type=int, required=True, help="extractions per paper")
    run.add_argument("--model", help="the arm's model (default: model in config.toml)")
    run.add_argument("--effort", choices=EFFORTS, help="the arm's effort (default: effort in config.toml)")
    run.add_argument("--skill-dir", type=Path, help="skill folder to copy into each session (default: the pinned copy)")
    run.add_argument("--input", choices=INPUT_MODES, default=PDF,
                     help="what the session reads: the PDF (default), the docling Markdown, or both")
    run.add_argument("--dry-run", action="store_true", help="print the plan; write nothing but this run's log")
    add_session_options(run)
    api = sub.add_parser("api", help="one Batch API request per paper, no tools (--direct: one paper as a "
                                         "Messages request); costs money")
    api.add_argument("--name", required=True, help="the experiment's folder name")
    api_pick = api.add_mutually_exclusive_group(required=True)
    api_pick.add_argument("--items", nargs="+", metavar="KEY", help="these item keys, in this order")
    api_pick.add_argument("--collection", action="append", metavar="NAME",
                          help="items in this Zotero collection or its sub-collections (repeatable)")
    api.add_argument("--input", choices=INPUT_MODES, default=PDF, help="the PDF, the docling Markdown, or both")
    api.add_argument("--skill-dir", type=Path, help="skill folder (default: the pinned copy)")
    api.add_argument("--model", help="the arm's model (default: model in config.toml)")
    api.add_argument("--effort", choices=EFFORTS, help="the arm's effort (default: effort in config.toml)")
    api.add_argument("--usd-total", type=float, help="spend at most this, when below api_usd_cap_per_run")
    add_poll_option(api)
    api.add_argument("--direct", action="store_true", help="one paper, sent on its own (not the Batch API)")
    api.add_argument("--dry-run", action="store_true",
                     help="print the plan and the estimate; send nothing, write nothing but this run's log")
    report = sub.add_parser("report", help="write <NAME>/report.md; embeds with the models already in the Hugging Face cache, downloads none")
    report.add_argument("--name", required=True)
    cons = sub.add_parser("consolidate", help="repeated consolidate sessions on one set of inputs")
    cons.add_argument("--name", required=True, help="the experiment's folder name")
    cons.add_argument("--repeats", type=int, help="sessions on the same inputs")
    cons.add_argument("--report-only", action="store_true",
                      help="rebuild consolidate_report.md from the saved proposals; run no session")
    cons.add_argument("--model", help="the arm's model (default: consolidate_model in config.toml)")
    cons.add_argument("--effort", choices=EFFORTS, help="the arm's effort (default: consolidate_effort)")
    cons.add_argument("--skill-dir", type=Path, help="skill folder to copy into each session (default: skill/consolidate)")
    # Consolidate runs on the subscription only; --dry-run prints one Batch API request's size.
    add_caps_options(cons)
    cons.add_argument("--dry-run", action="store_true",
                      help="print one Batch API request's size, the sessions a run of --repeats would start and "
                           "the caps it would stop at; run nothing, write nothing but this run's log")
    summ = sub.add_parser("summaries", help="repeated summaries sessions on named concepts")
    summ.add_argument("--name", required=True, help="the experiment's folder name")
    summ.add_argument("--concepts", nargs="+", metavar="NAME", default=[], help="the concepts, both parts due")
    summ.add_argument("--repeats", type=int, default=1, help="sessions per batch on the same inputs (default 1)")
    summ.add_argument("--report-only", action="store_true",
                      help="rebuild summaries_report.md from the saved repeats; run no session")
    summ.add_argument("--model", help="the arm's model (default: summary_model in config.toml)")
    summ.add_argument("--effort", choices=EFFORTS, help="the arm's effort (default: summary_effort)")
    summ.add_argument("--skill-dir", type=Path,
                      help="skill folder to copy into each session (default: skill/summarize-concepts)")
    _route_arguments(summ)
    eqs = sub.add_parser("equations", help="repeated equations fill sessions on named items")
    eqs.add_argument("--name", required=True, help="the experiment's folder name")
    eqs.add_argument("--keys", nargs="+", metavar="KEY", default=[], help="the items whose null equations are run")
    eqs.add_argument("--repeats", type=int, default=1, help="sessions per batch on the same inputs (default 1)")
    eqs.add_argument("--model", help="the arm's model (default: equations_model in config.toml)")
    eqs.add_argument("--effort", choices=EFFORTS, help="the arm's effort (default: equations_effort)")
    eqs.add_argument("--skill-dir", type=Path,
                     help="skill folder to copy into each session (default: skill/transcribe-equations)")
    eqs.add_argument("--reference", type=Path, help="YAML of expected answers to compare with")
    _route_arguments(eqs)
    for sub_parser in (summ, eqs):
        add_caps_options(sub_parser)
    args = parser.parse_args(argv)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    cfg = with_poll(cfg, args)
    # Every run's full log in <data_dir>/logs/runs/.
    with run_console(cfg.data_dir, run_id_for(f"experiment-{args.action}"), out):
        return _dispatch(parser, args, cfg, out)


def _route_arguments(parser: argparse.ArgumentParser) -> None:
    """An `api-` arm on the Batch API over the experiment's own inputs."""
    parser.add_argument("--route", choices=("subscription", "batch_api"), default="subscription",
                        help="batch_api: an api- arm on the Batch API (costs money; try --dry-run first)")
    parser.add_argument("--usd-total", type=float, help="batch_api: spend at most this, when below api_usd_cap_per_run")
    add_poll_option(parser)
    parser.add_argument("--dry-run", action="store_true",
                        help="print the plan and the sessions a run would start (batch_api: price the requests); "
                             "start and send nothing, write nothing but this run's log")


def _route_checks(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    if args.usd_total is not None and (args.route != "batch_api" or args.usd_total < 0):
        parser.error("--usd-total goes with --route batch_api and must be at least 0")


def _built(cfg: Config, name: str, inputs: str) -> bool:
    """Inputs count as built once due.json is there, as the runners test: it is written last, so a folder
    without it is a build cut short, which the run rebuilds from the names given now."""
    return (cfg.data_dir / "experiments" / name / inputs / "due.json").is_file()


def _dispatch(parser: argparse.ArgumentParser, args: argparse.Namespace, cfg: Config, out: TextIO) -> int:
    if args.action in ("consolidate", "summaries", "equations"):
        # Their subscription sessions check the experiment task's caps, with this run's options over them.
        sessions.configure(sessions.settings_for(cfg, "experiment", None, args.five_hour_max, args.weekly_max))
    if args.action == "report":
        return run_report(cfg, args.name, out)
    if args.action == "api":
        if args.usd_total is not None and args.usd_total < 0:
            parser.error("--usd-total must be at least 0")
        return run_api(cfg, ApiOptions(name=args.name, input=args.input, items=args.items,
                                       collections=args.collection, skill_dir=args.skill_dir, model=args.model,
                                       effort=args.effort, usd_total=args.usd_total, direct=args.direct,
                                       dry_run=args.dry_run), out=out)
    if args.action == "summaries":
        if args.report_only:
            return summaries_report_only(cfg, args.name, out)
        if args.repeats < 1:
            parser.error("--repeats must be at least 1")
        if not args.concepts and not _built(cfg, args.name, "summaries-inputs"):
            parser.error("--concepts is needed for a new experiment")
        _route_checks(parser, args)
        return run_summaries_experiment(cfg, SummariesOptions(args.name, tuple(args.concepts), args.repeats,
                                                              args.model, args.effort, args.skill_dir, args.route,
                                                              args.usd_total, args.dry_run), out=out)
    if args.action == "equations":
        if args.repeats < 1:
            parser.error("--repeats must be at least 1")
        if not args.keys and not _built(cfg, args.name, "equations-inputs"):
            parser.error("--keys is needed for a new experiment")
        _route_checks(parser, args)
        return run_equations_experiment(cfg, EquationsOptions(args.name, tuple(args.keys), args.repeats, args.model,
                                                              args.effort, args.skill_dir, args.reference,
                                                              args.route, args.usd_total, args.dry_run), out=out)
    if args.action == "consolidate":
        if args.report_only:
            return report_only(cfg, args.name, out)
        if not args.dry_run and (args.repeats is None or args.repeats < 1):
            parser.error("--repeats must be at least 1")
        return run_consolidate_experiment(cfg, ConsolidateOptions(args.name, args.repeats or 1, args.model,
                                                                  args.effort, args.skill_dir, args.dry_run), out=out)
    if args.repeats < 1:
        parser.error("--repeats must be at least 1")
    return run_experiment(cfg, RunOptions(name=args.name, repeats=args.repeats, items=args.items,
                                          collections=args.collection, model=args.model, effort=args.effort,
                                          skill_dir=args.skill_dir, dry_run=args.dry_run, input=args.input,
                                          **session_options(args)), out=out)
