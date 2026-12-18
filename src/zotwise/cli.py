"""zotwise: pass A (index), pass B (render), pass C (hubs), or all three.

With no version, the corpus is the newest JSON per item key across <data_dir>/out/
(ignoring _superseded/ and _invalid/). A version argument resolves to <data_dir>/out/<version>/ alone,
for comparison renders. --vault is the vault root and defaults to vault_root in config.toml; paper notes
go to <vault>/Literature/Extractions and hubs to <vault>/Literature/Connections/Concepts.
    zotwise all                                # A, database, B, C over the newest-per-key corpus (takes the library lock)
    zotwise render                             # pass B alone, into the configured vault (library lock)
    zotwise render data/out/0.5.2/X.json       # pass B, one file
    zotwise hubs   [--dry-run]                 # pass C alone (library lock unless a dry run)
    zotwise all    0.4.4 --vault compare/0.4.4 --index-dir compare/0.4.4/.index
                                                # comparison render: a version needs both other folders
    zotwise zotero inventory                   # read Zotero, refresh the snapshot <data_dir>/zotero/inventory.json
    zotwise zotero inventory --if-changed      # the same, only when Zotero's library version moved; quiet otherwise
    zotwise zotero authorize                   # ask Zotero for a local API key (discovery adds ticked papers)
    zotwise migrate-keys 0.5.2 [--dry-run]     # one-time: stems to Zotero item keys
    zotwise ingest [--limit N] [--items KEY ...] [--collection C ...] [--model M] [--effort L] [--dry-run]
    zotwise ingest status | clear-hold KEY ... | release KEY ... | rerun KEY ... | adopt --experiment N --arm A KEY=REPEAT ...
    zotwise refs resolve [--limit N] | status  # citation graph: OpenAlex and Crossref
    zotwise consolidate [--dry-run]            # pass 2 merges; takes the library lock
    zotwise merges review | accept ID ... | reject ID ... | revert RUN_ID
    zotwise map build | name | place | regroup | status   # the concept map; build and name start one model session
    zotwise summaries [--dry-run] [--limit N] [--concepts NAME ...] [--explainers] [--all] [--split-refused] | status
                                                # concept summaries and explainers; takes the library lock
    zotwise equations fill [--dry-run] [--limit N] [--keys KEY ...] [--redo] [--no-render] | status
                                                # null equations from page images; takes the library lock
    zotwise check [--items KEY ...] [--dry-run] [--suspects]   # integrity checks; takes the library lock
    zotwise check calibrate [--sample N]       # scores for the thresholds; writes data/checks/calibration.*
    zotwise db build | status                  # corpus database; build takes the library lock
    zotwise mcp [--print-config]               # ask tool server over stdio; never locks
    zotwise ask eval --name N [--only 1,2,19] [--dry-run] | ask eval report --name N
                                                # the ask evaluation; subscription only, library lock
    zotwise discovery status                   # library abstracts, vectors, candidates
    zotwise discovery library-abstracts | vectors   # OpenAlex abstracts and vectors for library papers
    zotwise discovery run (--dry-run | --plan) [--feeds F,...] [--since DATE]
                                                # fetch the feeds and store candidates; --plan sends nothing
    zotwise discovery enrich --refresh primary-topic | language   # OpenAlex fields for stored candidates
    zotwise discovery tidy [-n]                # store upkeep; a real discovery run ends with it (both locks)
    zotwise discovery compact                  # give the space the tidy freed back to the disk (VACUUM)
    zotwise related compare                    # both embedding candidates side by side
    zotwise logs status | slim [--apply]       # the logs' sizes; slim session transcripts (--apply writes)
    zotwise doctor [--no-zotero] [--json]      # is this install ready: one line per check; reads only,
                                               # apart from a writability probe
    zotwise control status | actions | help [ACTION] | jobs | log JOB | holds | report weekly|discovery
    zotwise control start ACTION [--param NAME=VALUE ...] [--allow-batch] [--yes] | stop JOB
                                                # what the Claude app and chat use; --json on each
    zotwise config show [--json] | set KEY VALUE [--apply] | init   # config.toml from the command line
    zotwise experiment run --name N (--items K ... | --collection C ...) --repeats R [--model M] [--effort L]
                            [--skill-dir P] [--dry-run]   # repeated extractions apart from the corpus
    zotwise experiment report --name N         # <data_dir>/experiments/<N>/report.md
    zotwise --version                          # the version and the commit this checkout is at; no run log

Index files live in <data_dir>/index/ unless --index-dir is given;
concepts_merges.yaml is read from <data_dir>/. Every pass reads the Zotero
snapshot <data_dir>/zotero/inventory.json, never Zotero itself, so rendering stays
offline and deterministic.
"""

import argparse
import logging
import sys
from pathlib import Path
from typing import List, Optional

from .cli_args import Parser, closest
from .config import Config, ConfigError, load_config
from .console import end_run_logs, forget_run_logs, is_quiet, progress, run_console, run_id_for, step, take_flags
from .checks.store import current_outcomes
from .db.build import build_database
from .db.stand_in import stand_in_records
from .eligibility import WHY, split
from .equations.store import read_current as read_fills
from .ingest.render_step import fingerprint_for, related_context, summary_context, unreadable_records
from .render import last_render
from .conceptmap.model import MapError
from .conceptmap.step import MapStep, prepare as map_prepare, write as map_write
from .lock import LIBRARY, Interrupted, LockHeld, locks, signals_raise
from .exit_codes import EXIT_LOCK
from .migrate import run_migrate
from .output_flags import LastLine, refuse_both
from .refs.graph import load_view
from .render.errors import RenderError
from .render.corpus import corpus_paths
from .related import step as embed_step
from .render.hubs import pass_c
from .render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_notes
from .render.paths import check_paths
from .render.zotero_meta import load_snapshot
from .zotero import run_authorize, run_if_changed, run_inventory

logger = logging.getLogger("renderer")


def _resolve_target(target: Optional[str], out_dir: Path) -> Path:
    """A .json path is used as given (single-file render); a version is its folder; none is out/."""
    if target is None:
        return out_dir
    if target.endswith(".json"):
        return Path(target)
    return out_dir / target


def main(argv: List[str] | None = None) -> int:
    # --verbose and --quiet are accepted by every command, wherever they are written; both at once is refused
    # before anything runs.
    taken = take_flags(sys.argv[1:] if argv is None else argv)
    if taken is None:
        return refuse_both()
    if taken[:1] == ["mcp"]:
        # The tool servers are long-lived and started by the Claude app, which ends them with a signal: they keep
        # Python's default ending, and their stdout is the protocol channel, never cut down.
        return _dispatch(taken)
    # Every run log this command opens ends with its exit code, worked out here because only main knows it.
    forget_run_logs()
    code = 1   # Python's own exit code for an exception that leaves main
    try:
        code = _main_run(taken)
        return code
    except SystemExit as exc:
        code = exc.code if isinstance(exc.code, int) else (0 if exc.code is None else 1)
        raise
    finally:
        end_run_logs(code)


def _main_run(taken: List[str]) -> int:
    # A stop (SIGTERM from a script, the app or launchd; SIGHUP from a closed terminal) unwinds like Ctrl-C:
    # every `finally` runs, so the command's claude sessions are killed (they run in a session of their own, which
    # no signal to this process or its group reaches), its locks released and its temp folders removed, and the
    # run console writes an interrupted line to the run log.
    try:
        with signals_raise():
            return _dispatch_output(taken)
    except Interrupted as exc:
        _stopped(f"Interrupted ({exc})", exc.detail)
        return 128 + exc.signum
    except KeyboardInterrupt:
        _stopped("Interrupted (Ctrl-C)", "")
        return 130


def _dispatch_output(taken: List[str]) -> int:
    if not is_quiet() or "-h" in taken or "--help" in taken or "--json" in taken:
        # --json output is one object: never cut down.
        return _dispatch(taken)
    # --quiet: what bypasses a run's console is kept, and only its last line printed at the end.
    sink = LastLine(sys.stdout)
    sys.stdout = sink
    try:
        return _dispatch(taken)
    finally:
        sys.stdout = sink.real
        sink.finish()


def _stopped(head: str, detail: str) -> None:
    """The one stop line, on stderr, where a caller keeping only stdout's last line still sees it."""
    tail = f"; {detail}" if detail else ""
    try:
        sys.stderr.write(f"{head}: no session of this run is left running, its locks are released{tail}.\n")
        sys.stderr.flush()
    except (OSError, ValueError):   # the terminal that sent SIGHUP may be gone
        pass


# Every first word zotwise takes.
COMMANDS = ("ingest", "refs", "experiment", "consolidate", "merges", "map", "summaries", "equations", "check", "mcp", "ask",
            "db", "discovery", "related", "logs", "doctor", "index", "render", "hubs", "all", "zotero", "migrate-keys",
            "control", "config")


def _dispatch(argv: List[str]) -> int:
    if argv[:1] == ["--version"]:
        # The version and the commit this checkout is at, so a bug report or the app can say which code ran.
        from .control.versions import REPO_ROOT, package_version, read_commit, short
        print(f"zotwise {package_version()} ({short(read_commit(REPO_ROOT))})")
        return 0
    if argv[:1] == ["ingest"]:
        # Ingest has its own subcommands and flags.
        from .ingest.command import ingest_main
        return ingest_main(argv[1:])
    if argv[:1] == ["refs"]:
        from .refs.command import refs_main
        return refs_main(argv[1:])
    if argv[:1] == ["experiment"]:
        from .experiment.command import experiment_main
        return experiment_main(argv[1:])
    if argv[:1] == ["consolidate"]:
        from .consolidate.command import consolidate_main
        return consolidate_main(argv[1:])
    if argv[:1] == ["merges"]:
        # The pending list, accept, reject, revert.
        from .consolidate.command import merges_main
        return merges_main(argv[1:])
    if argv[:1] == ["map"]:
        # The concept map: build, name, place, regroup, status.
        from .conceptmap.command import map_main
        return map_main(argv[1:])
    if argv[:1] == ["summaries"]:
        from .summaries.command import summaries_main
        return summaries_main(argv[1:])
    if argv[:1] == ["equations"]:
        from .equations.command import equations_main
        return equations_main(argv[1:])
    if argv[:1] == ["check"]:
        from .checks.command import check_main
        return check_main(argv[1:])
    if argv[:1] == ["mcp"]:
        # The ask tool server, or its desktop configuration block.
        from .ask.command import mcp_main
        return mcp_main(argv[1:])
    if argv[:1] == ["ask"]:
        from .ask.eval_command import ask_main
        return ask_main(argv[1:])
    if argv[:1] == ["db"]:
        from .db.command import db_main
        return db_main(argv[1:])
    if argv[:1] == ["discovery"]:
        from .discovery.command import discovery_main
        return discovery_main(argv[1:])
    if argv[:1] == ["logs"]:
        from .logs.command import logs_main
        return logs_main(argv[1:])
    if argv[:1] == ["doctor"]:
        from .doctor import doctor_main
        return doctor_main(argv[1:])
    if argv[:1] == ["control"]:
        # Status, the action catalogue, jobs: what the Claude app and a chat use.
        from .control.command import control_main
        return control_main(argv[1:])
    if argv[:1] == ["config"]:
        from .config_file import config_main
        return config_main(argv[1:])
    if argv[:1] == ["related"]:
        # Imports nothing heavy until a model is actually loaded.
        from .related.compare import related_main
        return related_main(argv[1:])
    if argv[:1] and not argv[0].startswith("-") and argv[0] not in COMMANDS:
        # A mistyped command: the closest names, one line, before any parser prints its usage.
        near = closest(argv[0], COMMANDS)
        sys.stderr.write(f"zotwise: unknown command {argv[0]!r}"
                         + (f"; did you mean {' or '.join(near)}?" if near else "; --help lists them") + "\n")
        return 2
    parser = Parser(prog="zotwise", description=__doc__.splitlines()[0])
    parser.add_argument("command", choices=["index", "render", "hubs", "all", "zotero", "migrate-keys"])
    parser.add_argument("target", nargs="?",
                        help="skill version (e.g. 0.5.2) or none for the newest-per-key corpus, or one JSON "
                             "path for `render`; for `zotero`, the subcommand (`inventory`: refresh the Zotero snapshot "
                             "data/zotero/inventory.json; or "
                             "`authorize`: ask Zotero for a local API key so discovery can add ticked papers)")
    parser.add_argument("--vault", type=Path,
                        help="vault root (default: vault_root in config.toml); a version render needs another one")
    parser.add_argument("--dry-run", action="store_true",
                        help="`hubs` and `migrate-keys` only: print every change without making it")
    parser.add_argument("--index-dir", type=Path,
                        help="the index files' folder [<data_dir>/index]; a version render or index needs another one")
    parser.add_argument("--if-changed", action="store_true",
                        help="`zotero inventory` only: ask Zotero for its library version first and retake the "
                             "snapshot only when it changed; quiet, exit 0 and no run log when Zotero does not "
                             "answer, nothing changed or the library lock is held (the app runs this before each "
                             "refresh); never opens Zotero")
    parser.add_argument("--version", action="store_true",
                        help="alone, before any command: print the version and the commit this checkout is at; "
                             "keeps no run log")
    args = parser.parse_args(argv)
    if args.version:
        # `zotwise --version` is answered before this parser; after a command it would be dropped silently.
        parser.error("--version goes alone: zotwise --version")
    if args.command == "zotero" and args.dry_run:
        parser.error("--dry-run applies to `hubs` and `migrate-keys` only; `zotero` has no --dry-run")
    if args.if_changed and (args.command, args.target) != ("zotero", "inventory"):
        parser.error("--if-changed applies to `zotero inventory` only")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        cfg = load_config()
    except ConfigError as exc:
        logger.error("%s", exc)
        return 1
    refused = _version_refused(args, cfg)
    if refused:
        sys.stderr.write(f"zotwise: {refused}\n")
        return 2
    if args.if_changed:
        # Keeps a run log only when it retakes the snapshot, so a check every 30 seconds leaves no trail.
        return run_if_changed(cfg)
    # A header, progress for long steps, a short summary, the log path.
    run_name = args.command if args.command != "zotero" else f"zotero-{args.target or 'inventory'}"
    with run_console(cfg.data_dir, run_id_for(run_name)):
        return _command(parser, args, cfg)


def _same(a: Path, b: Path) -> bool:
    """One folder however it is written: relative, with `.` or `..`, or through a link."""
    return a.expanduser().resolve() == b.expanduser().resolve()


def _in_corpus(target: Path, out_dir: Path) -> bool:
    """The corpus folder itself, or one record under it. Both sides resolved, so a data folder reached through a
    symlink still counts as the library's corpus."""
    if target.suffix == ".json":
        return out_dir.expanduser().resolve() in target.expanduser().resolve().parents
    return _same(target, out_dir)


def _version_refused(args: argparse.Namespace, cfg: Config) -> Optional[str]:
    """Why a version render cannot run, or None. A version folder is an old or other extraction set: rendering it
    into the configured vault would replace every note with that version's and delete the hubs it does not claim,
    and pass A would replace the canonical index. So it is a comparison, written only into other folders."""
    version = args.target is not None and not args.target.endswith(".json")
    if args.command == "index" and version:
        if args.index_dir is None or _same(args.index_dir, cfg.index_dir):
            return (f"`index {args.target}` refused: an index of a version needs --index-dir, a folder other than "
                    "the configured index, which it would replace")
        return None
    if args.command not in ("all", "render", "hubs") or not version:
        return None
    if args.vault is None or args.index_dir is None \
            or _same(args.vault, cfg.vault_root) or _same(args.index_dir, cfg.index_dir):
        return (f"`{args.command} {args.target}` refused: a render with a version is a comparison, so it needs "
                "both --vault and --index-dir, each a folder other than the configured vault and index")
    return None


def _writes_configured(args: argparse.Namespace, cfg: Config, vault: Path, index_dir: Path) -> bool:
    """Whether this pass writes the configured vault or index, which an ingest or check may be writing too."""
    if args.dry_run:
        return False
    if args.command == "all" and args.target is None:
        # The corpus render also builds the corpus database and the embeddings cache.
        return True
    writes_index = args.command in ("index", "all") and _same(index_dir, cfg.index_dir)
    writes_vault = args.command in ("render", "hubs", "all") and _same(vault, cfg.vault_root)
    return writes_index or writes_vault


def _command(parser: argparse.ArgumentParser, args: argparse.Namespace, cfg: Config) -> int:
    if args.command == "zotero":
        if args.target == "authorize":
            return run_authorize(zotero_api=cfg.zotero_api)
        if args.target != "inventory":
            parser.error("the zotero subcommands are `inventory` and `authorize`")
        return run_inventory(cfg)
    vault = args.vault if args.vault is not None else cfg.vault_root
    if args.command == "migrate-keys":
        if args.target is None:
            parser.error("migrate-keys needs a version")
        return run_migrate(args.target, cfg.data_dir, vault, dry_run=args.dry_run)
    target = _resolve_target(args.target, cfg.out_dir)
    index_dir = args.index_dir if args.index_dir is not None else cfg.index_dir
    if args.command in ("index", "hubs", "all") and not target.is_dir():
        parser.error(f"pass A and pass C need a corpus directory ({target} is not one); "
                     "there is no single-file index or hub render")
    if args.command == "render" and not target.exists():
        parser.error(f"{target} does not exist")
    if args.dry_run and args.command != "hubs":
        parser.error("--dry-run applies to `hubs` and `migrate-keys` only")
    step(f"zotwise {args.command} {target}" + (f", vault {vault}" if args.command != "index" else "")
         + (" (dry run)" if args.dry_run else ""))
    if _writes_configured(args, cfg, vault, index_dir):
        # The configured vault and index are the library's, so writing them takes the library lock, keeping
        # the pass from writing alongside an ingest or check. A comparison render writes elsewhere and does not.
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        try:
            with locks(cfg.data_dir, (LIBRARY,), f"{args.command} (render)"):
                code = _passes(args, cfg, vault, target, index_dir)
                if code == 0 and args.command != "index" and _same(vault, cfg.vault_root) and target.is_dir():
                    # The status's `last render` is the last one that worked in the configured vault: a whole
                    # corpus, never one note (`render X.json`). The render itself worked, so a record that cannot
                    # be written (a full disk) warns and fails nothing.
                    try:
                        last_render.record(cfg.data_dir, args.command)
                    except OSError as exc:
                        logger.warning("the last render record could not be written: %s", exc)
                return code
        except LockHeld as exc:
            logger.error("%s", exc)
            return EXIT_LOCK
    return _passes(args, cfg, vault, target, index_dir)


def _passes(args: argparse.Namespace, cfg: Config, vault: Path, target: Path, index_dir: Path) -> int:
    """Pass A, B and C as the command asks, after the argument checks in `main`."""
    try:
        if args.command != "index":
            check_paths(vault, cfg.layout)
        # Every pass reads the snapshot: names and paper order (A), notes (B), hub labels (C).
        snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
        paths = [target] if target.suffix == ".json" else corpus_paths(target)
        # The corpus render holds out items gone from Zotero or whose PDF is missing or changed, so they
        # count nowhere until restored or extracted again; a comparison render (a version folder) renders
        # what it is given.
        in_corpus = _in_corpus(target, cfg.out_dir)
        corpus, held = split(paths, snapshot, cfg.state_path) if in_corpus else (paths, {})
        # A corpus JSON that will not parse, or has a field of the wrong shape, keeps its concepts and hub rows from
        # the corpus database, as the ingest render does, so this render does not delete or park the hubs only it
        # carried.
        unreadable = unreadable_records(paths, snapshot) if in_corpus else {}
        # Named under the command that skipped it: `index` and `hubs` render no notes.
        said = args.command if args.command in ("index", "hubs") else "render"
        for name, why in sorted(unreadable.items()):
            logger.error("%s: skipped %s: %s", said, name, why)
        in_held = {p.name for p in corpus}
        stand_ins = (stand_in_records(cfg.corpus_db_path, [Path(n).stem for n in unreadable if n in in_held])
                     if in_corpus else {})
        if held:
            step(f"Held out of the corpus: {len(held)} (" + ", ".join(f"{k} {WHY[w]}" for k, w in
                                                                    sorted(held.items())[:5])
                 + (f", +{len(held) - 5} more" if len(held) > 5 else "") + ")")
        if args.command in ("index", "all"):
            step(f"Index: {pass_a(paths, index_dir, cfg.merges_path, snapshot, held, stand_ins)}")
        if args.command == "index":
            return 0
        status = 0
        # The reference layer, read-only; absent before any `refs resolve` or ingest run.
        refs = load_view(cfg.state_path, cfg.refs_dir)
        related = None
        if args.command == "all" and args.target is None:
            # Embed the profiles missing from the cache first (local; the network only for a model not
            # downloaded yet), then build the database between pass A and pass B, since pass B reads
            # `related` from it (None while no model is configured).
            for line in embed_step.run_step(cfg, corpus, snapshot):
                step(f"Embeddings: {line}")
            with progress(None, "corpus database"):
                db = build_database(cfg, snapshot, corpus, index_dir, refs,
                                    fingerprint_for(cfg, {"items": list(snapshot.values())}, refs), held)
            step(f"Database: {db.line()}")
            status = 0 if db.ok else 1
            related = related_context(cfg, snapshot)
        if args.command in ("render", "all"):
            # An unreadable record keeps its note as it is, as in the ingest render: it is not a failed note.
            readable = [p for p in paths if p.name not in unreadable]
            notes = render_notes(readable, vault, index_dir, snapshot, refs, related, cfg.layout,
                                 read_fills(cfg.equations_path), held, current_outcomes(cfg.checks_path))
            step(f"Notes: {notes.rendered} rendered, {len(notes.changed)} changed, {notes.renamed} renamed, "
                 f"{len(notes.failed)} failed" + (f" ({', '.join(notes.failed)})" if notes.failed else ""))
            status = (1 if notes.failed else 0) or status
            if target.suffix == ".json" and target.name in unreadable:
                # Asked for this one note: a record that cannot be read is that render's failure, not 0 rendered.
                status = 1
        if args.command in ("hubs", "all"):
            entries = _load_yaml(index_dir / INDEX_NAME) or []
            # The concept map only on the corpus render into the configured vault: a comparison render or
            # another vault has no map of its own.
            concept_map = map_prepare(cfg, dry_run=args.dry_run) if in_corpus and _same(vault, cfg.vault_root) \
                else MapStep()
            report = pass_c(corpus, vault, entries, load_notenames(index_dir), snapshot, dry_run=args.dry_run,
                            layout=cfg.layout, summaries=summary_context(cfg), map_lines=concept_map.hub_lines(),
                            stand_ins=stand_ins)
            step(f"Hubs{' (dry run)' if args.dry_run else ''}: {report.total}, {len(report.written)} "
                 f"{'to write' if args.dry_run else 'written'}, {len(report.renamed)} renamed, "
                 f"{len(report.moved)} moved, "
                 f"{len(report.deleted)} orphans deleted, {len(report.parked)} parked, {len(report.failed)} failed")
            status = status or (1 if report.failed else 0)
            if concept_map.view is not None:
                map_write(cfg, concept_map, dry_run=args.dry_run)
                step(f"Map{' (dry run)' if args.dry_run else ''}: {concept_map.line()}")
                status = status or (1 if concept_map.notes and concept_map.notes.failed else 0)
        return status
    except (RenderError, MapError) as exc:
        logger.error("%s", exc)
        return 1
