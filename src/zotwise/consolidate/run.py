"""`zotwise consolidate [--dry-run] [--model M] [--effort L]`: build the inputs, run one session over
the whole vocabulary, check its proposals and apply them. Takes the library lock.

The session writes its proposals in parts (skill 0.2.0), so a stop partway keeps what it wrote: the parts are
taken in order up to the first missing or unparseable one and checked as one file. They are applied on ok, and also
after a refusal, a usage limit or an error ending on the model asked for alone; the last run advances on ok and on
a refusal, so a vocabulary refused at the same place is not retried every week. A dry run builds the inputs into a
throwaway folder, prints their sizes and writes nothing else.
`--model` and `--effort` replace consolidate_model and consolidate_effort for one run; config.toml is not written.

The refusal fallback, off unless `consolidate_refusal_models` is set: a refused run is followed, in the same
invocation, by one run on the first listed model, then (refused again) one on the next. The parts applied before the
refusal are inputs, as for any later run, so a fallback run covers the rest. Each is a full session over the whole
vocabulary, with its own run id (`<run id>-fallback1`, ...) and run log line. Usage is read before each fallback
session starts (the weekly run's caps); when the caps say wait, none starts and the invocation ends as a usage
limit does (exit 3), the parts already applied kept. The main session checks the caps the same way before it starts.
The weekly gate advances once for the whole invocation, from its first run's start.
"""

import logging
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO, Tuple

from .. import sessions
from ..config import Config
from ..console import alert, current, examples, progress, result, run_console, run_id_for, say, verbose_now
from ..logs.slim import slim_after_session
from ..run_lines import result_line, start_line, usage_line
from ..experiment.plan import skill_hash
from ..ingest import state as st
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.protected import protected_paths
from ..ingest.report import append_log
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_UNREACHABLE
from ..render.passes import INDEX_NAME, _load_yaml
from ..refusal_fallback import Model, Tally, header_line, label, models_for
from ..run_options import override_lines
from ..sessions import caps_line, thresholds_for
from .apply import apply_checked, describe
from .checks import Checked, check, verb
from .inputs import PARTS, InputError, InputSize, build_inputs, read_parts_table
from .parts import TakenParts, joined_text, parts_summary, take_parts
from .request_size import measure
from .session import AUTH, CONSOLIDATE_SKILL_DIR, OK, REFUSED, USAGE_LIMIT, SessionResult, run_session
from ..ingest.transcript import login_stop
from .store import StoreError, read_entries, rejected_path
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)
LAST_RUN = "consolidate_last_run"   # state database meta key: when the last applied run started


def last_run(cfg: Config) -> Optional[datetime]:
    conn = st.open_readonly(cfg.state_path)
    if conn is None:
        return None
    try:
        value = st.get_meta(conn, LAST_RUN)
    finally:
        conn.close()
    return datetime.fromisoformat(value.replace("Z", "+00:00")) if value else None


def size_line(sizes: List[InputSize]) -> str:
    """The input sizes on one line."""
    return ("Inputs: " + ", ".join(f"{s.name} {s.lines} lines" for s in sizes)
            + f"; ~{sum(s.tokens for s in sizes)} tokens")


def parts_line(table: Path) -> str:
    """How many parts the session writes its proposals in, by source."""
    rows = [line.split("\t") for line in table.read_text(encoding="utf-8").splitlines()[1:]]
    by = Counter(r[2] for r in rows if len(r) > 2)
    return (f"Parts: {len(read_parts_table(table))} (review {by.get('review', 0)}, "
            f"vocabulary {by.get('vocabulary', 0)})")


def size_lines(sizes: List[InputSize]) -> List[str]:
    return [f"  {s.name:<15} {s.lines:>7} lines  ~{s.tokens:>8} tokens" for s in sizes] + \
           [f"  {'total':<15} {sum(s.lines for s in sizes):>7} lines  ~{sum(s.tokens for s in sizes):>8} tokens"]


def _skill_missing(skill_dir: Path) -> Optional[str]:
    if (skill_dir / "SKILL.md").is_file():
        return None
    return (f"{skill_dir} has no SKILL.md: the consolidate skill is not pinned yet. "
            "Until a copy is pinned there, only --dry-run runs.")


def proposal_counts(entries: List[Dict[str, Any]]) -> str:
    counts = Counter((verb(e), e.get("confidence")) for e in entries)
    parts = []
    for v in ("absorb", "broader", "relate"):
        total = sum(n for (vv, _), n in counts.items() if vv == v)
        by = ", ".join(f"{c} {counts[(v, c)]}" for c in ("high", "medium", "low") if counts[(v, c)])
        parts.append(f"{v} {total}" + (f" ({by})" if by else ""))
    return ", ".join(parts)


def _usage_line(res: SessionResult) -> str:
    u = res.usage or {}
    return (f"Tokens: input {u.get('input_tokens')}, cache write {u.get('cache_creation_input_tokens')}, "
            f"cache read {u.get('cache_read_input_tokens')}, output {u.get('output_tokens')}; "
            f"turns {u.get('num_turns')}; cost {u.get('total_cost_usd')} USD; {res.seconds}s")


def report_text(run_id: str, res: SessionResult, proposals: List[Any], checked: Optional[Checked],
                applied: List[Dict], pending: List[Dict], verbose: bool = True,
                taken: Optional[TakenParts] = None) -> str:
    """The run report. Without `verbose` the counts only: the applied, pending and dropped lists are in the
    log and on the screen with --verbose. The parts line and the parts not applied,
    by name, are always shown."""
    lines = [f"Consolidate run {run_id}: {res.outcome}" + (f" ({res.reason})" if res.reason else "")]
    if taken is not None and taken.total:
        lines.append(f"Parts: {len(taken.written)} of {taken.total} written; {parts_summary(taken, res.outcome)}")
        if taken.not_taken:
            lines.append("Parts not applied: " + (", ".join(taken.not_taken) if verbose else examples(taken.not_taken)))
    if checked is not None:
        lines.append(f"Proposals: {len(proposals)}: {proposal_counts([p for p in proposals if isinstance(p, dict)])}")
        lines.append(f"Applied to concepts_merges.yaml: {len(applied)}")
        lines += [f"  {describe(e)}" for e in applied] if verbose else []
        lines.append(f"Pending in merges_review.yaml: {len(pending)} (zotwise merges review)")
        lines += [f"  {e['id']}  {describe(e)}  ({e['confidence']})" for e in pending] if verbose else []
        lines.append(f"Dropped: {len(checked.dropped)}")
        lines += [f"  {describe(e) if isinstance(e, dict) else e}: {why}" for e, why in checked.dropped] \
            if verbose else []
    lines.append(_usage_line(res))
    return "\n".join(lines)


Usage = Callable[[], Optional[str]]


def usage_check(cfg: Config, five_hour_max: Optional[float] = None, weekly_max: Optional[float] = None) -> Usage:
    """Before the main session and each fallback session, consolidate's caps
    (`[usage.consolidate]`, this run's --five-hour-max and --weekly-max over them), as `sessions` reads them before
    each start: None when a session may start, else why not. Both at 100: no check."""
    rule = thresholds_for(cfg, "consolidate", five_hour_max, weekly_max)
    if rule.off:
        return lambda: None
    return lambda: rule.stop_reason(cfg.data_dir)


def run_consolidate(cfg: Config, dry_run: bool = False, extractor: Extractor = run_claude,
                    out: Optional[TextIO] = None, skill_dir: Path = CONSOLIDATE_SKILL_DIR,
                    verbose: Optional[bool] = None, model: Optional[str] = None,
                    effort: Optional[str] = None, no_fallback: bool = False, usage: Optional[Usage] = None,
                    five_hour_max: Optional[float] = None, weekly_max: Optional[float] = None) -> int:
    """`verbose` None takes --verbose as cli.main read it (console.is_verbose). `model` and `effort` are this
    run's --model and --effort (None: config.toml's). Subscription sessions only (no Batch API route, see
    request_size.py). `no_fallback`: this run's --no-fallback; `usage` the check before each session (tests pass a
    fake), else consolidate's caps with this run's --five-hour-max and --weekly-max over them."""
    out = out or sys.stdout
    # A copy of the config with this run's model and effort, so everything below uses them; the original is
    # kept only to say what differs from config.toml.
    run_cfg = replace(cfg, consolidate_model=model or cfg.consolidate_model,
                      consolidate_effort=effort or cfg.consolidate_effort)
    overrides = override_lines(run_cfg.consolidate_model, run_cfg.consolidate_effort, cfg.consolidate_model,
                               cfg.consolidate_effort)
    # One session, no pool: the settings only carry the caps in force to the start line.
    sessions.configure(sessions.settings_for(cfg, "consolidate", 1, five_hour_max, weekly_max))
    if dry_run:
        with run_console(cfg.data_dir, run_id_for("consolidate-dry-run"), out, verbose=verbose):
            try:
                with tempfile.TemporaryDirectory(prefix="zotwise-consolidate-") as tmp:
                    sizes = build_inputs(cfg, Path(tmp), last_run(cfg))
                    parts = parts_line(Path(tmp) / PARTS)
                    # What one Batch API request over these inputs would need (no network).
                    try:
                        measured = measure(run_cfg, Path(tmp), skill_dir)
                    except FileNotFoundError as exc:
                        measured = [f"One Batch API request not measured: {exc.filename} is missing"]
            except (InputError, StoreError) as exc:
                alert(str(exc), out)
                return 1
            say("DRY RUN: inputs built in a temp folder and deleted; nothing written but this run's log.", out)
            say("\n".join([start_line(run_cfg.consolidate_model, run_cfg.consolidate_effort)] + overrides), out)
            fallback = header_line(_models(run_cfg, no_fallback))
            if not fallback.endswith(": off"):
                say(fallback, out)
            if verbose_now():
                # Where each cap comes from (config table or built in): a dry run's detail.
                say(caps_line(cfg, "consolidate", rule=thresholds_for(cfg, "consolidate", five_hour_max,
                                                                         weekly_max)), out)
            say("\n".join(size_lines(sizes)), out)
            say(parts, out)
            say("\n".join(measured), out)
            return 0
    missing = _skill_missing(skill_dir)
    if missing:
        alert(missing, out)
        return 1
    if extractor is run_claude and shutil.which("claude") is None:
        # Unreachable, as in every command that starts a session (2), not an error.
        alert("The `claude` command is not on PATH, nothing written: install Claude Code or fix PATH", out)
        return EXIT_UNREACHABLE
    run_id = utc_stamp()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    with run_console(cfg.data_dir, f"{run_id}-consolidate", out, verbose=verbose):
        try:
            with locks(cfg.data_dir, (LIBRARY,), f"consolidate {run_id}", lambda m: say(m, out)):
                return _invocation(run_cfg, run_id, extractor, out, skill_dir, overrides,
                                   _models(run_cfg, no_fallback),
                                   usage or usage_check(cfg, five_hour_max, weekly_max))
        except LockHeld as exc:
            alert(str(exc), out)
            return EXIT_LOCK


def _models(cfg: Config, no_fallback: bool) -> Tuple[Model, ...]:
    """The refusal fallback list this run uses (none under --no-fallback), less the run's own model."""
    own = (cfg.consolidate_model, cfg.consolidate_effort)
    return tuple(m for m in models_for(cfg.consolidate_refusal_models, no_fallback) if m != own)


def _invocation(cfg: Config, run_id: str, extractor: Extractor, out: TextIO, skill_dir: Path,
                overrides: Sequence[str] = (), models: Sequence[Model] = (), usage: Optional[Usage] = None) -> int:
    """The run, then one fallback run per listed model while each is refused; the weekly gate once."""
    # Full precision: a JSON written earlier in the same second must not count as arriving after this run.
    started_at = datetime.now(timezone.utc).isoformat()
    # The main session checks the caps too; at one it does not start, the run ends as after a usage
    # limit (exit 3) and the weekly gate is left as it was, so the next run tries again.
    why = usage() if usage is not None else None
    if why is not None:
        alert(f"Stopped: {why}", out)
        # Its run log line as after a usage limit, so the weekly note and the app see a run that stopped, not none.
        now = utc_iso()
        append_log(cfg.data_dir / "run_log.jsonl", {
            "type": "consolidate", "run_id": run_id, "started": now, "ended": now, "outcome": USAGE_LIMIT,
            "reason": why, "model": cfg.consolidate_model, "effort": cfg.consolidate_effort,
            "skill_hash": skill_hash(skill_dir), "served": [], "proposals": 0, "applied": 0, "pending": [],
            "dropped": [], "usage": None, "seconds": None, "tool_warning": None, "parts_total": 0,
            "parts_written": [], "parts_applied": [], "parts_not_applied": [], "parts": None})
        return EXIT_LIMIT
    code, res = _run(cfg, run_id, extractor, out, skill_dir, overrides, models)
    first = res.outcome
    tally = Tally()
    for k, model in enumerate(models, 1):
        if res.outcome != REFUSED:
            break
        why = usage() if usage is not None else None
        if why is not None:
            # A cap ends the run as a usage limit does (exit 3); the gate still advances for the refusal below.
            say(f"Refusal fallback: no run on {label(model)}: {why}", out)
            alert(f"Stopped: {why}", out)
            code = EXIT_LIMIT
            break
        tally.went(model)
        fid = f"{run_id}-fallback{k}"
        say(f"Refusal fallback: consolidate run {fid} on {label(model)}", out)
        code, res = _run(replace(cfg, consolidate_model=model[0], consolidate_effort=model[1]), fid, extractor, out,
                         skill_dir, (), models, model, run_id)
        if res.outcome == OK:
            tally.stored(model)
        elif res.outcome == REFUSED:
            tally.refused_on(model)
    if first in (OK, REFUSED):
        # A refused run counts as a run for the weekly gate, so a vocabulary refused at the same
        # place is not retried every week; a usage limit or an error does not, and the gate runs it again.
        # Advanced once for the whole invocation, from its first run's start.
        conn = st.connect(cfg.state_path)
        try:
            st.set_meta(conn, LAST_RUN, started_at)
        finally:
            conn.close()
    if tally:
        say("\n".join(tally.lines("ok")), out)
    return code


def _run(cfg: Config, run_id: str, extractor: Extractor, out: TextIO, skill_dir: Path,
         overrides: Sequence[str] = (), models: Sequence[Model] = (), fallback: Optional[Model] = None,
         fallback_of: Optional[str] = None) -> Tuple[int, SessionResult]:
    """One consolidate session, applied and reported; (exit code, its result). `fallback`: the listed model this run is
    a refusal fallback run on, after run `fallback_of`; its run log line says so."""
    started = utc_iso()
    built = session_tmp(cfg.data_dir) / f"consolidate-{run_id}-inputs"
    logs = cfg.data_dir / "logs" / "consolidate"
    try:
        sizes = build_inputs(cfg, built, last_run(cfg))
        vocabulary = _load_yaml(cfg.index_dir / INDEX_NAME) or []
        decisions, rejected = read_entries(cfg.merges_path), read_entries(rejected_path(cfg))
    except (InputError, StoreError) as exc:
        shutil.rmtree(built, ignore_errors=True)
        alert(str(exc), out)
        return 1, SessionResult("failed", str(exc))
    fallback_line = header_line(models)
    say("\n".join([f"Consolidate run {run_id}: skill {skill_hash(skill_dir)[:8]}",
                   start_line(cfg.consolidate_model, cfg.consolidate_effort), *overrides,
                   # The refusal fallback is off by default, which says nothing new.
                   *([] if fallback_line.endswith(": off") else [fallback_line])]), out)
    say(size_line(sizes), out)
    try:
        with progress(None, "consolidate session"):
            res = run_session(built, session_tmp(cfg.data_dir) / f"consolidate-{run_id}", logs / f"{run_id}.log",
                              protected_paths(cfg), cfg.consolidate_model, cfg.consolidate_effort, extractor, skill_dir)
        # The session is classified; nothing in this run reads its transcript again.
        slim_after_session(logs / f"{run_id}.log", cfg.keep_full_transcripts)
    finally:
        shutil.rmtree(built, ignore_errors=True)
    taken = take_parts(res.parts, res.part_names)
    if res.parts:
        # Kept beside the transcript: what the session wrote, every part, whatever was applied, headed by the
        # model and effort that wrote it and each part by its file name (YAML comments).
        head = f"# consolidate run {run_id}: model {cfg.consolidate_model}, effort {cfg.consolidate_effort}\n"
        (logs / f"{run_id}.proposals.yaml").write_text(head + joined_text(res.parts), encoding="utf-8")
    proposals: List[Any] = []
    checked: Optional[Checked] = None
    applied: List[Dict] = []
    pending: List[Dict] = []
    if res.outcome == OK and not taken.taken:
        # A clean session whose first part is missing or does not parse: nothing to apply, as a file that
        # does not parse fails the run today.
        res.outcome, res.reason = "failed", f"{parts_summary(taken, 'ok')}; nothing applied"
    if (res.outcome == OK or res.partway) and taken.taken:
        proposals = taken.entries
        checked = check(proposals, vocabulary, decisions, rejected)
        applied, pending = apply_checked(cfg, run_id, checked.kept)
    # The run log line first: the merges are already applied, so the record of this run must not depend on
    # building the report below.
    append_log(cfg.data_dir / "run_log.jsonl", {
        "type": "consolidate", "run_id": run_id, "started": started, "ended": utc_iso(), "outcome": res.outcome,
        "reason": res.reason, "model": cfg.consolidate_model, "effort": cfg.consolidate_effort,
        "skill_hash": skill_hash(skill_dir), "served": res.served, "proposals": len(proposals),
        "applied": len(applied), "pending": [e["id"] for e in pending],
        "dropped": [[describe(e) if isinstance(e, dict) else str(e), why] for e, why in (checked.dropped if checked else [])],
        "usage": res.usage, "seconds": res.seconds, "tool_warning": res.tool_warning,
        # The parts: what weekly_run.sh reads to show a partial run.
        "parts_total": taken.total, "parts_written": taken.written, "parts_applied": taken.taken,
        "parts_not_applied": taken.not_taken, "parts": parts_summary(taken, res.outcome) if taken.total else None,
        # Only on a refusal fallback run; the weekly note sums these.
        **({"fallback_of": fallback_of, "refusal_fallback": [
            {"model": label(fallback), "sent": 1, "ok": int(res.outcome == OK),
             "refused": int(res.outcome == REFUSED)}]} if fallback is not None else {})})
    con = current()
    verbose = con is None or con.verbose
    text = report_text(run_id, res, proposals, checked, applied, pending, verbose, taken)
    if not verbose and con is not None:
        # All of it is in the log, whatever the flag.
        con.file_log.info("%s", report_text(run_id, res, proposals, checked, applied, pending, taken=taken))
    say(text, out)
    if (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    result(result_line(f"{res.outcome}, {len(applied)} applied, {len(pending)} pending", cfg.data_dir), out)
    if res.setup_warning:
        logger.warning("the session loaded the user's own setup: %s", res.setup_warning)
    if res.tool_warning:
        logger.warning("%s", res.tool_warning)
    if res.outcome == AUTH:
        alert(login_stop("the consolidate session", res.limit_text or ""), out)
        return EXIT_UNREACHABLE, res
    if res.outcome == USAGE_LIMIT:
        return EXIT_LIMIT, res
    return (0 if res.outcome == OK else 1), res
