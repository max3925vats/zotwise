"""`zotwise summaries [--dry-run] [--limit N] [--concepts NAME ...] [--explainers] [--all] [--model M]
[--effort L] [--split-refused]` and
`zotwise summaries status`.

    zotwise summaries --dry-run          # what is due, with packet sizes; writes nothing but its run log
    zotwise summaries                    # sessions, checks, store, re-render; takes the library lock
    zotwise summaries status             # qualifying, stored (explainers by kind), due by reason, oldest,
                                          # concepts refused on a model with the retry command, and
                                          # hidden summaries citing papers outside the corpus (--verbose)

`--parse-only` anywhere in a run's arguments checks them with the same parser and exits 0, running nothing
(scripts/auto_run.sh checks a batch command this way before it waits or runs). With
`--concepts`, it also resolves the names as a run would (due.name_problems) and exits 1 when one is not a
qualifying concept, writing one `NAME_PROBLEM<TAB>name<TAB>why` line per such name to stderr: auto_run.sh
--groups checks a groups file this way, and scripts/auto_usage.py turns the names into line numbers.
"""

import logging
import sys
from collections import Counter
from typing import List, Optional, Set, TextIO

from ..cli_args import Parser, no_options
from ..config import Config, ConfigError, load_config
from ..console import alert, is_verbose
from ..run_options import with_poll, add_fallback_option, add_model_options, add_route_options, add_session_options, route_options, \
    session_options
from .due import due_concepts, name_problems
from .keys import carried_explainer, carried_summary, outside_corpus
from .library import Library, LibraryError, library_merged, library_moves, load_library
from ..refusal_fallback import models_for
from . import fallback as summaries_fallback
from .api_route import open_keys
from .refused import held_back, marks_in_library, retry_model, status_lines
from .run import DEFAULT_LIMIT, SummaryOptions, held_line, run_summaries
from .store import Current, oldest_summary, read_current

logger = logging.getLogger(__name__)


def run_status(cfg: Config, out: TextIO) -> int:
    """Reads only; no lock and no run log, like `ingest status` and `db status`."""
    try:
        lib = load_library(cfg)
    except LibraryError as exc:
        alert(f"{exc}", out)
        return 1
    current = read_current(cfg.summaries_path)
    moves = library_moves(current.written_from(), lib)
    for old, new in moves.items():
        current.rows[new] = current.rows.pop(old)
    qualifying = [c for c in lib.concepts.values() if c.count >= cfg.summary_min_papers]
    long_tier = sum(1 for c in qualifying if c.count >= cfg.explainer_long_min_papers)
    # A survivor counts the text carried over from the names it absorbed.
    merged = library_merged(current.keys(), lib)
    summarized = sum(1 for c in qualifying if carried_summary(current, c.key, merged.get(c.key, ()), c.papers))
    kinds = Counter(x.explainer_kind for c in qualifying
                    if (x := carried_explainer(current, c.key, merged.get(c.key, ()))) is not None)
    # Due as a run would send it: refused concepts held back (or going straight to a fallback model), and those in
    # an open batch left to it.
    marks = marks_in_library(cfg.summaries_path, lib, moves)
    due, held = held_back(due_concepts(lib, current, cfg), marks, cfg.summary_model, False)
    direct, held = summaries_fallback.direct(held, marks, models_for(cfg.summary_refusal_models, False))
    waiting = open_keys(cfg.data_dir)
    in_batch = sum(1 for d in [*due, *direct] if d.concept.key in waiting)
    due = [d for d in [*due, *direct] if d.concept.key not in waiting]
    reasons: Counter = Counter()
    for d in due:
        if d.summary:
            reasons[f"summary {d.summary}"] += 1
        if d.explainer:
            reasons[f"explainer {d.explainer} ({d.tier})"] += 1
    oldest = oldest_summary(current)
    lines = [
        f"Summaries store: {cfg.summaries_path}" + ("" if cfg.summaries_path.exists() else " (none yet)"),
        f"Concepts qualifying ({cfg.summary_min_papers} or more papers): {len(qualifying)}, of which "
        f"{long_tier} with {cfg.explainer_long_min_papers} or more (long explainer)",
        f"With a library summary: {summarized}",
        "With an explainer: " + (", ".join(f"{k} {v}" for k, v in sorted(kinds.items())) or "none")
        + f" ({sum(kinds.values())})",
        f"Due: {len(due)} concepts" + (" (" + ", ".join(f"{k} {v}" for k, v in sorted(reasons.items())) + ")"
                                       if reasons else ""),
        *([f"In an open Batch API batch: {in_batch}"] if in_batch else []),
        *([held_line(held, cfg.summary_model)] if held else []),
        "Oldest summary: " + (f"{oldest.canonical or oldest.concept_key}, {oldest.written_at[:10]}" if oldest else "none"),
        *status_lines(marks, retry_model(cfg.summary_refusal_models)),
        *_hidden_lines(current, {c.key for c in qualifying}, lib),
    ]
    out.write("\n".join(lines) + "\n")
    return 0


def _hidden_lines(current: Current, qualifying: Set[str], lib: Library) -> List[str]:
    """Stored summaries of concepts below the minimum or gone that cite papers outside
    the corpus. Hidden and not due, so the build line leaves them out; listed here so none is lost from view."""
    _, hidden = outside_corpus(current, qualifying, lib.papers)
    if not hidden:
        return []
    lines = [f"Hidden, not due: {len(hidden)} stored summaries of concepts below summary_min_papers or no longer "
             "in the index cite papers outside the corpus" + ("" if is_verbose() else " (--verbose lists them)")]
    if is_verbose():
        for key, keys in sorted(hidden.items()):
            c = lib.concepts.get(key)
            where = f"{c.count} papers" if c is not None else "not in the index"
            lines.append(f"  {key} ({where}): {', '.join(keys)}")
    return lines


PARSE_ONLY = "--parse-only"
NAME_PROBLEM = "summaries: unknown concept"


def check_names(names: List[str]) -> int:
    """--parse-only with --concepts: 0 when every name is a qualifying concept, else 1 with one line per
    problem on stderr. The same resolver as a run, so a groups file is checked before any wait or run."""
    try:
        cfg = load_config()
        lib = load_library(cfg)
    except (ConfigError, LibraryError) as exc:
        sys.stderr.write(f"{exc}\n")
        return 1
    problems = name_problems(lib, cfg, names)
    for name, why in problems:
        sys.stderr.write(f"{NAME_PROBLEM}\t{name}\t{why}\n")
    return 1 if problems else 0


def summaries_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    parse_only = PARSE_ONLY in argv
    argv = [a for a in argv if a != PARSE_ONLY]
    if argv[:1] == ["status"]:
        if parse_only:
            # Only a run is checked this way; status is not a batch command.
            sys.stderr.write("zotwise summaries status: not a batch command\n")
            return 1
        no_options("zotwise summaries status", "concepts qualifying, stored and due, read only", argv[1:],
                   ["zotwise summaries status"])
        try:
            cfg = load_config()
        except ConfigError as exc:
            alert(f"{exc}", out)
            return 1
        return run_status(cfg, out)
    parser = Parser(prog="zotwise summaries", description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="list what is due and the packet sizes; write nothing but its run log")
    parser.add_argument("--limit", type=int, default=DEFAULT_LIMIT, help=f"concepts in one run (default {DEFAULT_LIMIT})")
    parser.add_argument("--concepts", nargs="+", metavar="NAME", default=[],
                        help="make these concepts' summaries due (only these)")
    parser.add_argument("--explainers", action="store_true",
                        help="with --concepts or --all: make their explainers due too")
    parser.add_argument("--all", dest="every", action="store_true", help="every qualifying concept's summary")
    add_model_options(parser, "summaries model")
    add_session_options(parser)
    add_route_options(parser, "summary_route")
    add_fallback_option(parser, "summary_refusal_models")
    parser.add_argument("--split-refused", action="store_true",
                        help="retry a refused batch in halves on the same model, this run only")
    parser.add_argument("--no-render", action="store_true",
                        help="skip the re-render at the end of this run; `zotwise all` renders the stored text")
    args = parser.parse_args(argv)
    if args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.concepts and args.every:
        parser.error("--concepts and --all do not go together")
    if args.explainers and not (args.concepts or args.every):
        parser.error("--explainers goes with --concepts or --all")
    if parse_only:
        return check_names(args.concepts) if args.concepts else 0
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    return run_summaries(with_poll(cfg, args), SummaryOptions(args.dry_run, args.limit, tuple(args.concepts), args.explainers,
                                             args.every, args.model, args.effort, args.split_refused,
                                             args.no_render, **session_options(args),
                                             **route_options(args), no_fallback=args.no_fallback), out=out)
