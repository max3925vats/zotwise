"""`zotwise discovery triage [--batch N] [--limit N] [--route R]` and `zotwise discovery triage-trial
[--configs M:E,...] [--route R] [--limit N] [--sample NAME] [--ticked] [--score]`.

`--ticked` reruns only the sample's papers that carry a call in its newest trial note and carries those calls
into the new note, pre-ticked, so `--score` scores the new configurations without new ticking.

Both take the discovery lock, as every model command does (a held lock stops them with one line), except
`triage-trial --score`, which only reads the store and the note. Both start model sessions or Batch API
requests, so they are run by hand.
"""

import argparse
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, cut, examples, result, say, verbose_now
from ...run_lines import result_line, usage_line
from ...ingest.extract import Extractor, run_claude
from ...lock import DISCOVERY, LockHeld, locks
from ..store import open_store, store_path
from .apikey import KeyFailure, check_not_expired
from .batch import ApiUnavailable, BatchRoute, default_client
from .context import Context, TriageError, load_context
from .run import EXIT_STOP, TriageOptions, report_lines, triage
from .monitor import KINDS, above_shares
from .sample import ensure_sample, load
from .store import ensure_tables
from .subscription import TRIAGE_SKILL_DIR, skill_version
from .trial import parse_configs, run_trial
from .trial_note import cost_rows, newest_note, note_path, note_text, read_data, read_ticks, score_lines

ClientFactory = Callable[[], Any]
DEFAULT_SAMPLE = "main"
DEFAULT_BATCH = 25          # weekly triage and the trial: candidates per session


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--batch", type=int, help="triage, triage-trial: candidates per session [25]; backlog "
                                                  "triage: candidates per ranked batch [200]")
    parser.add_argument("--limit", type=int, help="triage: at most N due candidates; triage-trial: the first N "
                                                  "of the sample; preprints published: at most N preprints")
    parser.add_argument("--route", choices=("subscription", "batch_api"), help="triage, triage-trial: the route "
                                                                               "(default triage_mode; trial: "
                                                                               "subscription)")
    parser.add_argument("--configs", help="triage-trial: MODEL:EFFORT,... (default the chosen model and the refusal fallback)")
    parser.add_argument("--sample", default=DEFAULT_SAMPLE, help="triage-trial: the sample's name [main]")
    parser.add_argument("--score", action="store_true", help="triage-trial: read the ticks and report agreement")
    parser.add_argument("--ticked", action="store_true", help="triage-trial: rerun only the papers called in the "
                                                              "newest trial note, carrying the calls")


def _locked(cfg: Config, holder: str, out: Optional[TextIO], body: Callable[[], int]) -> int:
    try:
        with locks(cfg.data_dir, (DISCOVERY,), holder, lambda m: say(m, out)):
            return body()
    except LockHeld as exc:
        alert(str(exc), out)
        return EXIT_STOP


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
    if args.batch < 1 or (args.limit is not None and args.limit < 1):
        alert("--batch and --limit must be at least 1", out)
        return 2

    def body() -> int:
        conn = open_store(store_path(cfg.data_dir))
        try:
            return triage_step(cfg, conn, items, args.run_id, TriageOptions(args.route, args.batch, args.limit), out,
                               extractor, client_factory, skill_dir)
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


def _score(cfg: Config, args: argparse.Namespace, out: Optional[TextIO], skill_dir: Path) -> int:
    conn = open_store(store_path(cfg.data_dir))
    try:
        ensure_tables(conn)
        members = load(conn, args.sample)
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
        rows = sorted(table[3:], key=lambda r: r.split("|")[3].strip(), reverse=True)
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


def trial_command(cfg: Config, items: Sequence[Dict[str, Any]], args: argparse.Namespace, out: Optional[TextIO],
                  extractor: Extractor = run_claude, client_factory: Optional[ClientFactory] = None,
                  skill_dir: Path = TRIAGE_SKILL_DIR, today: Optional[date] = None) -> int:
    if args.batch is None:
        args.batch = DEFAULT_BATCH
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
        return BatchRoute((client_factory or default_client)())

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
                               args.batch, api, out)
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
