"""`zotwise discovery triage [--batch N] [--limit N] [--route R]` and `zotwise discovery triage-trial
[--configs M:E,...] [--route R] [--limit N] [--sample NAME] [--ticked] [--score]`.

`--variant B|C|D` runs one arm of the redesign test on a sample drawn from ticks (arms.py), on the subscription
only, with `--limit` counting what is left; `--left` says how much is left. `--skill-dir` runs another copy of the
skill (an arm needs paper-triage 0.3.0 or later while production keeps its pinned copy).

`--score-ticks` scores every arm against the ticks (tick_score.py) and only reads the store.

`--from-ticks` draws the named sample from the reading ticks by stratum (tick_sample.py) and runs nothing.

`--ticked` reruns only the sample's papers that carry a call in its newest trial note and carries those calls
into the new note, pre-ticked, so `--score` scores the new configurations without new ticking.

Both take the discovery lock, as every model command does (a held lock stops them with one line), except
`triage-trial --score`, which only reads the store and the note. Both start model sessions or Batch API
requests, so they are run by hand.
"""

import argparse
import json
import re
import sqlite3
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...run_options import add_poll_option, usd_amount
from ...config import Config
from ...console import alert, cut, examples, result, say, verbose_now
from ...run_lines import result_line, usage_line
from ...ingest.extract import Extractor, run_claude
from ...lock import DISCOVERY, LockHeld, locks
from ...exit_codes import EXIT_LOCK
from ..store import open_store, open_store_readonly, store_path
from .apikey import KeyFailure, check_not_expired
from .batch import ApiUnavailable, BatchRoute, default_client
from .context import Context, TriageError, load_context
from .run import EXIT_STOP, TriageOptions, below_one, report_lines, triage
from .monitor import KINDS, above_shares
from .sample import ensure_sample, load
from .store import ensure_tables
from ..ticks import ensure_table as ensure_ticks_table
from .arms import ARMS, arm_context
from .tick_sample import SampleError, ensure_tick_sample, strata_lines
from .tick_sample import load as load_tick_sample
from .tick_score import report as tick_report
from .tick_score import scores as tick_scores
from .tick_score import write_report
from .subscription import TRIAGE_SKILL_DIR, skill_version
from .trial import DEFAULT_CONFIGS, EXIT_LIMIT, parse_configs, run_trial
from .trial_note import cost_rows, newest_note, note_path, note_text, read_data, read_ticks, score_lines

ClientFactory = Callable[[], Any]
DEFAULT_SAMPLE = "main"
DEFAULT_BATCH = 25          # weekly triage and the trial: candidates per session


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--batch", type=int, help="triage, triage-trial: candidates per session [25]; backlog "
                                                  "or backfill triage: candidates per ranked batch [200]")
    parser.add_argument("--limit", type=int, help="triage: at most N due candidates; triage-trial: the first N "
                                                  "of the sample; preprints published: at most N preprints")
    parser.add_argument("--route", choices=("subscription", "batch_api"), help="triage, triage-trial: the route "
                                                                               "(default triage_mode; trial: "
                                                                               "subscription)")
    add_poll_option(parser)
    parser.add_argument("--usd-total", type=usd_amount, metavar="X",
                        help="triage, explore triage: Batch API spend at most X US dollars this run, on its route or "
                             "a fallback (when lower than api_usd_cap_per_run, or explore's --usd-cap); "
                             "triage-trial: the same on the Batch API route only, which has no fallback")
    parser.add_argument("--configs", help=f"triage-trial: MODEL:EFFORT,... [{','.join(DEFAULT_CONFIGS)}; --variant: "
                                          "triage_model at triage_effort]")
    parser.add_argument("--sample", default=DEFAULT_SAMPLE, help="triage-trial: the sample's name [main]")
    parser.add_argument("--score", action="store_true", help="triage-trial: read the ticks and report agreement")
    parser.add_argument("--ticked", action="store_true", help="triage-trial: rerun only the papers called in the "
                                                              "newest trial note, carrying the calls")
    parser.add_argument("--from-ticks", action="store_true", help="triage-trial: draw the named sample from the "
                                                                  "reading ticks, by stratum (no model work)")
    parser.add_argument("--variant", choices=ARMS, help="triage-trial: run one arm of the redesign test on a sample "
                                                        "drawn from ticks (B today's inputs, C with ticks as "
                                                        "examples, D as C with the interests file)")
    parser.add_argument("--skill-dir", type=Path, help="triage-trial: the paper-triage skill folder to run "
                                                       "[skill/paper-triage]")
    parser.add_argument("--score-ticks", action="store_true", help="triage-trial: score each arm on a sample drawn "
                                                                   "from ticks and write the report, read only")
    parser.add_argument("--left", action="store_true", help="triage-trial --variant: how many of the sample the "
                                                            "arm has still to judge, read only")


def _locked(cfg: Config, holder: str, out: Optional[TextIO], body: Callable[[], int]) -> int:
    try:
        with locks(cfg.data_dir, (DISCOVERY,), holder, lambda m: say(m, out)):
            return body()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_LOCK


def triage_step(cfg: Config, conn: Any, items: Sequence[Dict[str, Any]], run_id: str, opts: TriageOptions,
                out: Optional[TextIO], extractor: Extractor = run_claude, client_factory: Optional[ClientFactory] = None,
                skill_dir: Path = TRIAGE_SKILL_DIR) -> int:
    """Triage on an open store, the lock held by the caller (the command, or `discovery run`)."""
    return triage_step_why(cfg, conn, items, run_id, opts, out, extractor, client_factory, skill_dir)[0]


def triage_step_why(cfg: Config, conn: Any, items: Sequence[Dict[str, Any]], run_id: str, opts: TriageOptions,
                    out: Optional[TextIO], extractor: Extractor = run_claude,
                    client_factory: Optional[ClientFactory] = None,
                    skill_dir: Path = TRIAGE_SKILL_DIR, version: Optional[str] = None) -> Tuple[int, str]:
    """As triage_step, with why it stopped (empty when it did not), for the Sunday run's notification. `version`:
    the version the run's scoring followed, when the run knows it."""
    try:
        ctx = load_context(cfg, conn, items, skill_dir, learned=True, version=version)
        totals = triage(ctx, cfg, run_id, opts, out, extractor, client_factory)
    except (TriageError, ApiUnavailable, KeyFailure) as exc:
        alert(str(exc), out)
        return EXIT_STOP, str(exc)
    for line in report_lines(ctx, run_id, totals):
        say(line, out)
    if totals.sessions and (usage := usage_line(cfg.data_dir)) is not None:
        # Subscription sessions ran: the usage they left.
        say(usage, out)
    result(result_line(f"triaged {sum(totals.by_route.values())} of {totals.due} due"
                       + (f"; stopped: {totals.stopped}" if totals.stopped else ""),
                       cfg.data_dir if totals.sessions else None), out)
    return totals.code, totals.stopped


def triage_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                   extractor: Extractor = run_claude, client_factory: Optional[ClientFactory] = None,
                   skill_dir: Path = TRIAGE_SKILL_DIR) -> int:
    if args.batch is None:
        args.batch = DEFAULT_BATCH
    if below_one(args.batch, args.limit):
        alert("--batch and --limit must be at least 1", out)
        return 2

    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            opts = TriageOptions(args.route, args.batch, args.limit, usd_total=getattr(args, "usd_total", None))
            return triage_step(cfg, conn, items, args.run_id, opts, out, extractor, client_factory, skill_dir)
        finally:
            conn.close()

    return _locked(cfg, f"discovery triage {args.run_id}", out, body)


def _header(ctx: Context, members: Sequence[Any], fresh: bool, ticked: bool = False) -> list:
    to = sum(1 for m in members if m.title_only)
    shares = above_shares(ctx.conn, ctx.bar.model_version, ctx.skip)
    which = (f"The {len(members)} sample papers you called in the last trial note (`--ticked`)" if ticked else
             f"Sample with {len(members)} candidates")
    return [f"{which}, above the bar of {ctx.bar.model_version}, ten score bands, "
            f"{to} title only" + (" (drawn this run)." if fresh else "."),
            f"Skill paper-triage {ctx.skill_version}, prompt {ctx.phash}; {len(ctx.hubs)} hubs. "
            "Trial verdicts are never labels.",
            "Share of scored candidates above the bar: " + "; ".join(
                f"{name} {above} of {scored}" + (f" ({100 * above / scored:.1f}%)" if scored else "")
                for (k, name), (scored, above) in zip(KINDS, (shares[0], shares[1]))) + "."]


_PERCENT = re.compile(r"\((\d+(?:\.\d+)?)%\)")


def best_first(rows: Sequence[str]) -> List[str]:
    """The agreement table's rows, the highest "Same verdict" percentage first; a row with none ("-") last. The
    cell reads "k (p%)", so sorting it as text would put 9 (90%) above 10 (95%)."""
    def agreement(row: str) -> float:
        found = _PERCENT.search(row.split("|")[3])
        return float(found.group(1)) if found else -1.0
    return sorted(rows, key=agreement, reverse=True)


def _score(cfg: Config, args: argparse.Namespace, out: Optional[TextIO], skill_dir: Path) -> int:
    # Read-only: scoring reads the store and the note, so it neither creates the store nor any table in it.
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("discovery triage-trial --score: no discovery store yet; run `zotwise discovery triage-trial` first",
              out)
        return 1
    try:
        try:
            members = load(conn, args.sample)
        except sqlite3.OperationalError:
            members = []            # a store from before the trial tables: no sample yet
        if not members:
            alert(f"no trial sample named {args.sample!r}: run `zotwise discovery triage-trial` first", out)
            return 1
        note = newest_note(cfg.vault_root / cfg.discovery_dir, args.sample)
        if note is None:
            alert(f"no trial note for sample {args.sample!r} in {cfg.discovery_dir}", out)
            return 1
        calls, doubled = read_ticks(note.read_text(encoding="utf-8"))
        data = read_data(conn, args.sample, members, skill_version(skill_dir))
    finally:
        conn.close()
    say(f"discovery triage-trial --score: {note.name}", out)
    table = score_lines(data, calls)
    if verbose_now():
        for line in table:
            say(line, out)
    else:
        # The first line counts the calls; each configuration's agreement is one table row, the best first.
        rows = best_first(table[3:])
        say(f"{table[0]}; {len(rows)} configurations", out)
        if calls:
            for line in cut([f"  {r.strip('| ').split(' | ')[0]}: same verdict "
                             f"{r.split('|')[3].strip()}" for r in rows]):
                say(line, out)
    if doubled:
        alert(f"ticked more than once, not counted: {len(doubled)} ({examples([str(d) for d in doubled])})", out)
    if verbose_now():
        say("Cost", out)
        for line in cost_rows(data):
            say(line, out)
    else:
        say(f"Agreement and cost tables: --verbose prints them; the calls are read from {note}", out)
    return 0


def _ticked(folder: Path, sample: str, members: Sequence[Any],
            out: Optional[TextIO]) -> Optional[Tuple[List[Any], Dict[int, str]]]:
    """`--ticked`: the sample's members called in its newest trial note, and those calls; None (with one line)
    when there is no note or no call in it."""
    note = newest_note(folder, sample)
    if note is None:
        alert(f"--ticked: no trial note for sample {sample!r} to read calls from", out)
        return None
    calls, doubled = read_ticks(note.read_text(encoding="utf-8"))
    called = [m for m in members if m.cand_id in calls]
    if not called:
        alert(f"--ticked: no calls ticked in {note.name}", out)
        return None
    say(f"--ticked: {len(called)} calls read from {note.name}"
        + (f"; ticked more than once, left out: {len(doubled)}" if doubled else ""), out)
    return called, {m.cand_id: calls[m.cand_id] for m in called}


def _from_ticks(cfg: Config, args: argparse.Namespace, out: Optional[TextIO]) -> int:
    """`--from-ticks`: draws (or reuses) the sample and prints its strata; no model work."""
    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            ensure_tables(conn)
            members, fresh = ensure_tick_sample(conn, args.sample, datetime.now(timezone.utc).isoformat())
        except SampleError as exc:
            alert(str(exc), out)
            return 1
        finally:
            conn.close()
        say(f"discovery triage-trial: sample {args.sample!r} from ticks, {len(members)} papers"
            + (" (drawn now)" if fresh else " (stored)"), out)
        for line in strata_lines(members):
            say(line, out)
        return 0

    return _locked(cfg, f"discovery triage-trial --from-ticks {args.run_id}", out, body)


RESULT_PREFIX = "trial-triage-result: "


def _arm_configs(cfg: Config, args: argparse.Namespace) -> List[Tuple[str, str]]:
    """An arm runs as production does unless --configs says otherwise."""
    return parse_configs(args.configs) if args.configs else [(cfg.triage_model, cfg.triage_effort)]


def _left(cfg: Config, args: argparse.Namespace, out: Optional[TextIO], skill_dir: Path) -> int:
    """`--variant V --left`: read only; each line ends `N left`."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("no discovery store yet", out)
        return 1
    version = skill_version(skill_dir)
    try:
        ids = {m.cand_id for m in load_tick_sample(conn, args.sample)}
        if not ids:
            alert(f"no sample from ticks named {args.sample!r}", out)
            return 1
        for model, effort in _arm_configs(cfg, args):
            got: Dict[int, Any] = {}
            try:
                got = {int(r[0]): r[1] for r in conn.execute(
                    "SELECT cand_id, verdict FROM trial_verdicts WHERE sample = ? AND variant = ? AND model = ? AND "
                    "effort = ? AND route = 'subscription' AND skill_version = ?",
                    (args.sample, args.variant, model, effort, version)) if int(r[0]) in ids}
            except sqlite3.OperationalError:
                pass                  # a store from before the arms: nothing judged
            failed = sum(1 for v in got.values() if v is None)
            say(f"arm {args.variant} ({model}:{effort}, skill {version}): {len(got)} of {len(ids)} judged"
                + (f" ({failed} could not be triaged)" if failed else "") + f", {len(ids) - len(got)} left", out)
    except sqlite3.OperationalError:
        alert(f"no sample from ticks named {args.sample!r}", out)
        return 1
    finally:
        conn.close()
    return 0


REPORT = Path("discovery") / "redesign_test_report.md"


def _score_ticks(cfg: Config, args: argparse.Namespace, out: Optional[TextIO], today: Optional[date]) -> int:
    """`--score-ticks`: reads the store only; writes <data_dir>/discovery/redesign_test_report.md."""
    conn = open_store_readonly(store_path(cfg.data_dir))
    if conn is None:
        alert("no discovery store yet", out)
        return 1
    try:
        members = load_tick_sample(conn, args.sample)
        arms = tick_scores(conn, args.sample, members) if members else []
    except sqlite3.OperationalError:
        members, arms = [], []
    finally:
        conn.close()
    if not members:
        alert(f"no sample from ticks named {args.sample!r}: run `triage-trial --sample {args.sample} --from-ticks`",
              out)
        return 1
    path = cfg.data_dir / REPORT
    write_report(path, tick_report(args.sample, members, arms, today or date.today()))
    say(f"discovery triage-trial --score-ticks: {args.sample}, {len(members)} papers", out)
    for a in arms:
        say(f"  {a.name}: kept {a.kept:.3f}, noise {a.noise:.3f}, {a.shown:.0f} shown per 1,000, judged {a.judged}"
            + (f", {a.missing} could not triage" if a.missing else "") + f"; {'passes' if a.passes else 'fails'}",
            out)
    say(f"Report: {path}", out)
    return 0


def _arm(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
         extractor: Extractor, skill_dir: Path) -> int:
    """`--variant`: one arm on the subscription; ends with a result line the unattended script reads."""
    if (args.route or "subscription") != "subscription":
        alert("triage-trial --variant runs on the subscription route only", out)
        return 2
    try:
        configs = _arm_configs(cfg, args)
    except ValueError as exc:
        alert(str(exc), out)
        return 2

    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            ensure_tables(conn)
            ensure_ticks_table(conn)
            members = load_tick_sample(conn, args.sample)
            if not members:
                alert(f"no sample from ticks named {args.sample!r}: run `triage-trial --sample {args.sample} "
                      "--from-ticks` first", out)
                return 1
            ctx = arm_context(cfg, conn, items, skill_dir, args.variant, args.sample, members, out)
            totals = run_trial(ctx, args.sample, members, configs, "subscription", args.limit, args.run_id, extractor,
                               args.batch, lambda: BatchRoute(None), out, args.variant)
        except TriageError as exc:
            alert(str(exc), out)
            say(RESULT_PREFIX + json.dumps({"exit_reason": "stopped", "queue_left": "", "triaged": 0,
                                            "usd_spent": 0, "window_status": ""}, sort_keys=True), out)
            return EXIT_STOP
        finally:
            conn.close()
        reason = ("usage_limit" if totals.code == EXIT_LIMIT else "stopped" if totals.stopped else
                  "done" if totals.left == 0 else "limit")
        say(f"arm {args.variant}: {totals.sent} judged this run, {totals.left} left", out)
        say(RESULT_PREFIX + json.dumps({"exit_reason": reason, "queue_left": totals.left, "triaged": totals.sent,
                                        "usd_spent": 0, "window_status": ""}, sort_keys=True), out)
        return totals.code

    return _locked(cfg, f"discovery triage-trial --variant {args.variant} {args.run_id}", out, body)


def trial_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                  extractor: Extractor = run_claude, client_factory: Optional[ClientFactory] = None,
                  skill_dir: Path = TRIAGE_SKILL_DIR, today: Optional[date] = None) -> int:
    if args.batch is None:
        args.batch = DEFAULT_BATCH
    if below_one(args.batch, getattr(args, "limit", None)):
        alert("--batch and --limit must be at least 1", out)
        return 2
    skill_dir = getattr(args, "skill_dir", None) or skill_dir
    if getattr(args, "variant", None):
        # A variant arm is its own command: --score and --ticked belong to the configuration trial, and
        # --from-ticks and --score-ticks to the sample's own steps; taking one of them silently would run
        # something other than what was asked.
        for flag in ("score", "ticked", "from_ticks", "score_ticks"):
            if getattr(args, flag, False):
                alert(f"--variant and --{flag.replace('_', '-')} do not go together", out)
                return 2
    if getattr(args, "from_ticks", False):
        return _from_ticks(cfg, args, out)
    if getattr(args, "score_ticks", False):
        return _score_ticks(cfg, args, out, today)
    if getattr(args, "variant", None) and getattr(args, "left", False):
        return _left(cfg, args, out, skill_dir)
    if getattr(args, "variant", None):
        return _arm(cfg, items, args, out, extractor, skill_dir)
    if args.score:
        return _score(cfg, args, out, skill_dir)
    try:
        configs = parse_configs(args.configs)
    except ValueError as exc:
        alert(str(exc), out)
        return 2
    route = args.route or "subscription"

    def api() -> BatchRoute:
        check_not_expired(cfg.anthropic_key_expires, today or date.today())
        return BatchRoute((client_factory or default_client)(), poll_minutes=cfg.api_batch_poll_minutes,
                          max_wait_hours=cfg.api_batch_max_wait_hours)

    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            ctx = load_context(cfg, conn, items, skill_dir, purpose="trial")
            stamp = datetime.now(timezone.utc).isoformat()
            members, fresh = ensure_sample(conn, args.sample, ctx.bar.model_version, ctx.skip, stamp)
            folder = cfg.vault_root / cfg.discovery_dir
            carried: Dict[int, str] = {}
            if getattr(args, "ticked", False):
                got = _ticked(folder, args.sample, members, out)
                if got is None:
                    return 1
                members, carried = got
            say(f"discovery triage-trial: sample {args.sample!r}, {len(members)} candidates"
                + (" (drawn now)" if fresh else " (stored)") + (", those you called" if carried else "")
                + f"; route {route}; configurations " + ", ".join(f"{m}:{e}" for m, e in configs)
                + (f"; first {args.limit}" if args.limit else ""), out)
            totals = run_trial(ctx, args.sample, members, configs, route, args.limit, args.run_id, extractor,
                               args.batch, api, out, usd_total=getattr(args, "usd_total", None))
            data = read_data(conn, args.sample, members, ctx.skill_version)
            folder.mkdir(parents=True, exist_ok=True)
            path = note_path(folder, today or date.today())
            path.write_text(note_text(data, today or date.today(), _header(ctx, members, fresh, bool(carried)), carried),
                            encoding="utf-8")
            say(f"Trial note: {path}", out)
            if totals.stopped:
                alert(f"Stopped: {totals.stopped}", out)
            return totals.code
        except (TriageError, ApiUnavailable, KeyFailure) as exc:
            alert(str(exc), out)
            return EXIT_STOP
        finally:
            conn.close()

    return _locked(cfg, f"discovery triage-trial {args.run_id}", out, body)
