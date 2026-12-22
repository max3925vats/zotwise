"""`zotwise ingest` and its subcommands.

    zotwise ingest [--limit N] [--items KEY ...] [--collection NAME ...] [--model M] [--effort L] [--dry-run]
    zotwise ingest --refused [--model M] [--items KEY ...] [--limit N] [--effort L] [--dry-run]
    zotwise ingest status
    zotwise ingest clear-hold KEY ...
    zotwise ingest release KEY ...
    zotwise ingest rerun KEY ... [--dry-run] [--model M] [--effort L]
    zotwise ingest rerun --older-only [KEY ...] [--limit N] [--dry-run] [--model M] [--effort L]
    zotwise ingest rerun --extracted-with MODEL [--model M] [--limit N] [--dry-run] [--effort L]
    zotwise ingest adopt --experiment NAME --arm ARM KEY=REPEAT ...
    zotwise ingest reclassify-limits [--dry-run]
    zotwise ingest reclassify-refusals [--dry-run]
    zotwise ingest reclassify-auth [--dry-run]

`--parse-only` anywhere in a batch command (plain ingest, `rerun`) checks its arguments with the same parser and
stops there: exit 0 when a real run would accept them, 2 with argparse's message when not. Nothing is read from
Zotero, no lock is taken. scripts/auto_run.sh asks this before it starts.
"""

import argparse
import json
import logging
import sqlite3
import sys
from collections import Counter
from pathlib import Path
from typing import Callable, List, Optional, TextIO

from ..cli_args import Parser, no_options
from ..config import Config, ConfigError, load_config
from ..console import alert, examples, run_console, run_id_for, verbose_now
from ..lock import LIBRARY, LOCK_WAIT_SECONDS, LockHeld, locks
from ..exit_codes import EXIT_LOCK
from ..refs.command import retracted_line, short, signal_line, snapshot_items
from ..refs.run import retracted_for, signal_for
from ..run_options import with_poll, add_fallback_option, add_model_options, add_route_options, add_session_options, \
    route_options, session_options
from ..render.corpus import newest_per_key, parse_version
from . import orphans
from . import state as st
from .driver import Options, run_ingest
from .extract import utc_iso
from .queue import extracted_keys
from .skill import SkillError, skill_version

logger = logging.getLogger(__name__)
SUBCOMMANDS = ("status", "clear-hold", "release", "rerun", "adopt", "reclassify-limits", "reclassify-refusals",
               "reclassify-auth")
PARSE_ONLY = "--parse-only"


def _status(cfg: Config, out: TextIO) -> int:
    version = skill_version()
    conn = st.open_readonly(cfg.data_dir / "state.sqlite")
    if conn is None:
        out.write("No state database yet: no ingest run has completed.\n")
        return 0
    # Holds matter only for papers not extracted, so the hold lists name only those.
    s = st.status(conn, version, extracted_keys(cfg.out_dir, version, st.verified_keys(conn, version)))
    conn.close()

    def show(title: str, rows: List[str]) -> None:
        # One line: the count and up to five keys. Empty sections, and every row with its reason, with --verbose.
        if verbose_now():
            out.write(f"{title}: {len(rows)}\n" + "".join(f"  {r}\n" for r in rows))
        elif rows:
            out.write(f"{title}: {len(rows)} ({examples([r.split()[0] for r in rows])})\n")

    def lines(text: str) -> str:
        return short(text) + "\n"

    out.write(f"Skill version {version}\n")
    out.write(version_counts_line(cfg) + "\n")
    # Read only here; the next ingest run moves them back.
    show("Rerun JSONs left aside by a stopped run", orphans.repair(cfg.out_dir, cfg.data_dir / "state.sqlite", True))
    show("Held after failures", [f"{r['item_key']} ({r['count']} failures, last: {r['last_reason']})"
                                 for r in s["held"]])
    show("Failure counts", [f"{r['item_key']} at {r['skill_version']}: {r['count']}"
                            f"{' held' if r['held'] else ''} ({r['last_reason']})" for r in s["failures"]])
    # Refused papers with their count and model, and refusal holds, apart.
    # Every refusal count, extracted papers included, so a model's refusals can be looked up.
    show("Refused papers", [f"{r['item_key']} with {r['model']}: {r['count']}{' held' if r['held'] else ''}"
                            f"{', extracted' if r['extracted'] else ''} ({r['last_reason']})" for r in s["refused"]])
    show("Held after refusals", [f"{k} (on {', '.join(m)})" for k, m in s["refusal_held"]])
    show("Model mismatches", [f"{k} served by {', '.join(m) or 'nothing reported'}" for k, m in s["model_mismatches"]])
    show("Last rerun ended in a model mismatch (skipped by --older-only and --extracted-with)",
         [f"{k} served by {', '.join(m) or 'nothing reported'}" for k, m in s["rerun_mismatches"]])
    show("PDFs changed since extraction", s["pdf_changed"])
    show("Metadata mismatches", [f"{k} ({', '.join(f)})" for k, f in s["metadata_mismatches"]])
    show("Items no longer in Zotero", s["not_in_zotero"])
    show("Shared-PDF holds", s["shared_pdf"])
    show("Wrong-PDF holds (attachment gate)", [f"{r['item_key']} (title score {r['score']}, {r['checked_at']})"
                                               for r in s["wrong_pdf"]])
    show("Released wrong-PDF holds (gate passes this file)", [f"{r['item_key']} ({r['released_at']})"
                                                               for r in s["released"]])
    out.write(lines(signal_line(signal_for(cfg, newest_per_key(cfg.out_dir)),
                                (cfg.unmatched_signal_share, cfg.unmatched_signal_min))))
    try:
        items = snapshot_items(cfg)
    except (OSError, KeyError, json.JSONDecodeError):
        items = []      # no snapshot yet: no library to check against
    out.write(lines(retracted_line(retracted_for(cfg, items))))
    return 0


def version_counts_line(cfg: Config) -> str:
    """Papers extracted at each skill version, counting each paper's newest JSON (the corpus's)."""
    counts = Counter(p.parent.name for p in newest_per_key(cfg.out_dir))
    # newest_per_key reads only version folders, so parse_version never gives None here; `or ()` is for the type.
    shown = ", ".join(f"{v}: {counts[v]}" for v in sorted(counts, key=lambda v: parse_version(v) or ()))
    return f"Papers per skill version (newest JSON per paper): {shown or 'none'}"


def _with_library_lock(cfg: Config, holder: str, out: TextIO, write: Callable[[sqlite3.Connection], int]) -> int:
    """A hand-run command that writes state.sqlite takes the library lock, waiting for it as a scheduled
    run does (`lock_waiting`), each waiting line naming the holder."""
    path = cfg.data_dir / "state.sqlite"
    if not path.exists():
        alert("No state database yet: nothing is held.", out)
        return 1
    def notify(message: str) -> None:
        out.write(message + "\n")
        out.flush()     # the waiting line shows while it waits

    try:
        with locks(cfg.data_dir, (LIBRARY,), holder, notify, wait=LOCK_WAIT_SECONDS):
            conn = st.connect(path)
            try:
                return write(conn)
            finally:
                conn.close()
    except LockHeld as exc:
        alert(f"{exc}; nothing changed", out)
        return EXIT_LOCK


def _clear_hold(cfg: Config, keys: List[str], out: TextIO) -> int:
    def write(conn: sqlite3.Connection) -> int:
        released = st.clear_holds(conn, keys, skill_version())
        out.write(f"Released: {', '.join(released) or 'none'}\n")
        not_held = [k for k in keys if k not in released]
        if not_held:
            out.write(f"Not held at this skill version: {', '.join(not_held)}\n")
        return 0
    return _with_library_lock(cfg, "ingest clear-hold", out, write)


def _release(cfg: Config, keys: List[str], out: TextIO) -> int:
    """Clear a false wrong_pdf hold: the paper's current PDF is accepted, and held again only if it changes."""
    def write(conn: sqlite3.Connection) -> int:
        released = st.release_wrong_pdf(conn, keys, utc_iso())
        out.write(f"Released: {', '.join(released) or 'none'}\n")
        not_held = [k for k in keys if k not in released]
        if not_held:
            out.write(f"No wrong-PDF hold: {', '.join(not_held)}\n")
        return 0
    return _with_library_lock(cfg, "ingest release", out, write)


def ingest_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    try:
        return _ingest_main(argv, out)
    except SystemExit as exc:
        # Arguments refused exit 2 in every command, argparse's own errors included; returned, not raised, so a
        # caller in the same process (the CLI's dispatcher, a test) gets the code as from any other refusal.
        if exc.code == 2:
            return 2
        raise


def _ingest_main(argv: List[str], out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    parse_only = PARSE_ONLY in argv
    argv = [a for a in argv if a != PARSE_ONLY]
    try:
        cfg = load_config()
    except ConfigError as exc:
        if not {"-h", "--help"} & set(argv):
            logger.error("%s", exc)
            return 1
        # Help needs no config: a new install reads it before writing config.toml. The defaults stand in for the
        # values the help text quotes, and parsing --help exits before anything uses them.
        cfg = Config(vault_root=Path("."), data_dir=Path("data"))
    if parse_only and argv[:1] and argv[0] in SUBCOMMANDS and argv[0] != "rerun":
        # Only a batch command is checked this way; the others would run, so they are refused.
        sys.stderr.write(f"zotwise ingest {argv[0]}: not a batch command\n")
        return 2
    try:
        if argv[:1] == ["status"]:
            no_options("zotwise ingest status", "holds, failures, refusals and mismatches, read only", argv[1:],
                       ["zotwise ingest status", "zotwise ingest status -v"])
            return _status(cfg, out)
        if argv[:1] == ["adopt"]:
            parser = Parser(prog="zotwise ingest adopt",
                                             description="make chosen experiment runs production extractions")
            parser.add_argument("--experiment", required=True, metavar="NAME")
            parser.add_argument("--arm", required=True, metavar="ARM")
            parser.add_argument("pairs", nargs="+", metavar="KEY=REPEAT")
            args = parser.parse_args(argv[1:])
            # Imported here: adopt reads experiment.plan, whose package imports the ingest driver.
            from .adopt import run_adopt
            with run_console(cfg.data_dir, run_id_for("ingest-adopt"), out):
                return run_adopt(cfg, args.experiment, args.arm, args.pairs, out)
        if argv[:1] == ["clear-hold"]:
            parser = Parser(prog="zotwise ingest clear-hold")
            parser.add_argument("keys", nargs="+", metavar="KEY")
            return _clear_hold(cfg, parser.parse_args(argv[1:]).keys, out)
        if argv[:1] == ["release"]:
            parser = Parser(prog="zotwise ingest release",
                                             description="clear a false wrong_pdf hold for the paper's current PDF")
            parser.add_argument("keys", nargs="+", metavar="KEY")
            return _release(cfg, parser.parse_args(argv[1:]).keys, out)
        if argv[:1] == ["rerun"]:
            return _rerun(cfg, argv[1:], out, parse_only)
        if argv[:1] == ["reclassify-limits"]:
            parser = Parser(prog="zotwise ingest reclassify-limits",
                                             description="remove failures that were usage-limit stops (one time)")
            parser.add_argument("--dry-run", action="store_true", help="list them; change nothing")
            from .reclassify import reclassify
            dry = parser.parse_args(argv[1:]).dry_run
            with run_console(cfg.data_dir, run_id_for("ingest-reclassify-limits"), out):
                return reclassify(cfg, out, dry)
        if argv[:1] == ["reclassify-refusals"]:
            parser = Parser(prog="zotwise ingest reclassify-refusals",
                                             description="move failures that were refusals to the refusal "
                                                         "count (one time)")
            parser.add_argument("--dry-run", action="store_true", help="list them; change nothing")
            from .reclassify_refusals import reclassify_refusals
            dry = parser.parse_args(argv[1:]).dry_run
            with run_console(cfg.data_dir, run_id_for("ingest-reclassify-refusals"), out):
                return reclassify_refusals(cfg, out, dry)
        if argv[:1] == ["reclassify-auth"]:
            parser = Parser(prog="zotwise ingest reclassify-auth",
                                             description="remove failures that were a claude login error (one time)")
            parser.add_argument("--dry-run", action="store_true", help="list them; change nothing")
            from .reclassify_auth import reclassify_auth
            dry = parser.parse_args(argv[1:]).dry_run
            with run_console(cfg.data_dir, run_id_for("ingest-reclassify-auth"), out):
                return reclassify_auth(cfg, out, dry)
    except SkillError as exc:
        alert(str(exc), out)
        return 1
    parser = Parser(prog="zotwise ingest", description=__doc__.splitlines()[0])
    # What a run does after its extractions, which no option shows; before the examples, which stay last.
    parser.epilog = ("after the extractions: references, embeddings, then the render and the corpus database when\n"
                     "what they read changed; while the last corpus database build skipped a record, every run builds\n"
                     "the database again, even with nothing else changed\n\n" + (parser.epilog or ""))
    parser.add_argument("--limit", type=int, help=f"papers to extract this run (default ingest_limit, {cfg.ingest_limit})")
    parser.add_argument("--items", nargs="+", metavar="KEY", help="only these item keys, in this order")
    parser.add_argument("--collection", action="append", metavar="NAME",
                        help="only items in this Zotero collection or its sub-collections (repeatable; a path "
                             "such as Parent/Child picks one of two same-named collections)")
    parser.add_argument("--refused", action="store_true",
                        help="run the refused papers not extracted (with --items, only those of them); papers "
                             "held for refusals on the model they would run on are skipped unless named with --items; "
                             "without --model, each paper starts on the first of extract_refusal_models that has not "
                             "refused it (on the last one when all have) and goes on down the list if refused again; "
                             "with an empty list or --no-fallback, the configured model")
    _run_options(parser)
    parser.add_argument("--dry-run", action="store_true", help="print the queue; change nothing")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if args.refused and args.collection:
        parser.error("--refused takes no --collection: it runs the refused papers, wherever they are")
    if parse_only:
        return 0
    return run_ingest(with_poll(cfg, args), Options(limit=args.limit, items=args.items, dry_run=args.dry_run, model=args.model,
                                   effort=args.effort, collections=args.collection, refused=args.refused,
                                   **session_options(args), **route_options(args), no_fallback=args.no_fallback), out=out)


def _rerun(cfg: Config, argv: List[str], out: TextIO, parse_only: bool = False) -> int:
    """Plain `rerun KEY ...` extracts listed papers again (a key never extracted is refused and named); `--older-only`
    (keys optional) reruns only papers whose newest JSON is older than the pinned skill; `--extracted-with MODEL` (no keys) every paper MODEL wrote.
    Only those two take --limit; every form takes --dry-run, which lists what would be rerun and writes nothing."""
    parser = Parser(prog="zotwise ingest rerun")
    parser.add_argument("keys", nargs="*", metavar="KEY",
                        help="extracted papers to extract again with the current skill; a key never extracted is "
                             "refused and named: extract it with `ingest --items`")
    parser.add_argument("--older-only", action="store_true",
                        help="only papers whose newest JSON is at an older skill version; with no keys, all of "
                             "them. A listed key never extracted is refused and named: extract it with "
                             "`ingest --items`. A paper whose last rerun ended in a model mismatch is skipped "
                             "(`ingest status` lists them); `ingest rerun KEY` still runs it")
    parser.add_argument("--extracted-with", metavar="MODEL",
                        help="every extracted paper whose note records MODEL, re-extracted with this run's model; "
                             "papers held for refusals on this run's model, or whose last rerun ended in a model "
                             "mismatch, are skipped and listed")
    parser.add_argument("--limit", type=int,
                        help="with --older-only or --extracted-with: papers to extract this run (default all)")
    parser.add_argument("--dry-run", action="store_true",
                        help="list what would be rerun, with the cost line; change nothing")
    _run_options(parser)
    args = parser.parse_args(argv)
    if args.extracted_with is not None:
        return _extracted_with(cfg, parser, args, out, parse_only)
    if not args.older_only:
        if not args.keys:
            parser.error("name the papers to rerun, or use --older-only")
        if args.limit is not None:
            parser.error("--limit goes with --older-only or --extracted-with")
        if parse_only:
            return 0
        return run_ingest(with_poll(cfg, args), Options(limit=len(args.keys), rerun=args.keys, dry_run=args.dry_run, model=args.model,
                                       effort=args.effort, **session_options(args), **route_options(args), no_fallback=args.no_fallback), out=out)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    if parse_only:
        return 0
    return run_ingest(with_poll(cfg, args), Options(limit=args.limit, rerun=args.keys, older_only=True, dry_run=args.dry_run,
                                   model=args.model, effort=args.effort, **session_options(args), **route_options(args), no_fallback=args.no_fallback), out=out)


def _extracted_with(cfg: Config, parser: argparse.ArgumentParser, args: argparse.Namespace, out: TextIO,
                    parse_only: bool) -> int:
    """`rerun --extracted-with MODEL`. Takes no keys, does not combine with
    --older-only, and refuses a run whose model is MODEL (those papers would only be extracted again by it)."""
    if args.keys:
        parser.error("--extracted-with takes no keys: it reruns every paper MODEL extracted")
    if args.older_only:
        parser.error("--extracted-with does not combine with --older-only")
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be at least 1")
    run_model = args.model or cfg.model
    if run_model == args.extracted_with:
        parser.error(f"this run's model is {run_model}, the model named by --extracted-with; "
                     "name another with --model")
    if parse_only:
        return 0
    return run_ingest(with_poll(cfg, args), Options(limit=args.limit, extracted_with=args.extracted_with, dry_run=args.dry_run,
                                   model=args.model, effort=args.effort, **session_options(args), **route_options(args), no_fallback=args.no_fallback), out=out)


def _run_options(parser: argparse.ArgumentParser) -> None:
    """--model and --effort override config.toml for this run only; --workers and the usage thresholds."""
    add_model_options(parser, "extraction model")
    add_session_options(parser)
    add_route_options(parser, "extract_route")
    add_fallback_option(parser, "extract_refusal_models")
