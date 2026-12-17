"""`zotwise experiment consolidate`: N consolidate sessions on identical inputs.

The inputs are built once per experiment, into <data_dir>/experiments/<NAME>/consolidate-inputs/, and every
repeat of every arm reads that same copy. Each repeat's proposals go to <arm>/proposals.<n>.yaml with its
transcript beside it: the parts taken in order, joined (skill 0.2.0),
or the one proposals.yaml a skill before 0.2.0 writes; the part files as written go to <arm>/parts.<n>/; a line
per session goes to consolidate_manifest.jsonl. Nothing is checked against or
applied to the merges files. A repeat with a kept proposals file is skipped, so the same command resumes after
a stop. The run ends with the agreement report (consolidate_report.py). Takes the library lock.
"""

import io
import json
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, TextIO

from ruamel.yaml import YAML

from .. import sessions
from ..console import alert, current, item, progress, say
from ..config import Config
from ..consolidate.inputs import DECISIONS, DOSSIER, PARTS, REJECTED, REVIEW, VOCABULARY, InputError, build_inputs
from ..consolidate.run import size_lines
from ..consolidate.parts import TakenParts, take_parts
from ..consolidate.session import AUTH, CONSOLIDATE_SKILL_DIR, OK, PROPOSALS, USAGE_LIMIT, SessionResult, run_session
from ..ingest.transcript import login_stop
from ..consolidate.store import StoreError
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.protected import protected_paths
from ..ingest.summary import duration
from ..lock import LIBRARY, LockHeld, locks
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from ..logs.slim import slim_after_session
from .consolidate_report import INPUTS, MANIFEST, REPORT, write_report
from .plan import MISSING_CLAUDE, PlanError, check_name, claude_missing, skill_hash
from ..run_lines import start_line
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)



@dataclass(frozen=True)
class ConsolidateOptions:
    name: str
    repeats: int
    model: Optional[str] = None
    effort: Optional[str] = None
    skill_dir: Optional[Path] = None
    # No Batch API arm (consolidate runs on the subscription only); a dry run prints what one request over the
    # inputs would need, runs nothing.
    dry_run: bool = False


def arm_name(model: str, effort: str, skill: Path) -> str:
    """<model>_<effort>, plus _<first 8 of the skill hash> unless the skill is the pinned copy, as for extraction
    arms."""
    h = skill_hash(skill)
    pinned = (CONSOLIDATE_SKILL_DIR / "SKILL.md").is_file() and h == skill_hash(CONSOLIDATE_SKILL_DIR)
    return f"{model}_{effort}" + ("" if pinned else f"_{h[:8]}")


def run_consolidate_experiment(cfg: Config, opts: ConsolidateOptions, extractor: Extractor = run_claude,
                               out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    try:
        name = check_name(opts.name)
    except PlanError as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    skill = (opts.skill_dir or CONSOLIDATE_SKILL_DIR).expanduser().resolve()
    if not (skill / "SKILL.md").is_file():
        alert(f"{skill} has no SKILL.md: pass --skill-dir with the lab's consolidate folder; nothing written", out)
        return 1
    model, effort = opts.model or cfg.consolidate_model, opts.effort or cfg.consolidate_effort
    root = cfg.data_dir / "experiments" / name
    if opts.dry_run:
        return _measure(cfg, root, model, effort, skill, out, opts.repeats)
    if claude_missing(extractor):
        alert(MISSING_CLAUDE, out)
        return EXIT_UNREACHABLE
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"experiment consolidate {name}", lambda m: say(f"{m}", out)):
            return _run(cfg, root, model, effort, skill, opts.repeats, extractor, out)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK


def _measure(cfg: Config, root: Path, model: str, effort: str, skill: Path, out: TextIO, repeats: int = 1) -> int:
    """What one Batch API request over the experiment's inputs (or this run's, built in a temporary
    folder) would hold and cost, and the sessions a run of `repeats` would start. Consolidate has no Batch API
    arm; nothing is sent or started, and nothing written but the run's log."""
    from dataclasses import replace as _replace
    from ..consolidate.request_size import measure
    import tempfile
    arm_cfg = _replace(cfg, consolidate_model=model, consolidate_effort=effort)
    say(f"Experiment {root.name}, arm {arm_name(model, effort, skill)}: one request's size, measured", out)
    if _built(root / INPUTS):
        say("\n".join(measure(arm_cfg, root / INPUTS, skill)), out)
    else:
        try:
            with tempfile.TemporaryDirectory(prefix="zotwise-consolidate-arm-") as tmp:
                build_inputs(cfg, Path(tmp), None)
                say("\n".join(measure(arm_cfg, Path(tmp), skill)), out)
        except (InputError, StoreError) as exc:
            alert(f"{exc}; nothing written", out)
            return 1
    folder = root / arm_name(model, effort, skill)
    todo = [n for n in range(1, repeats + 1) if not (folder / f"proposals.{n}.yaml").exists()]
    say(f"Would start {len(todo)} session{'' if len(todo) == 1 else 's'}" + (f": repeat {', '.join(map(str, todo))}" if todo else "")
        + (f"; {repeats - len(todo)} repeat(s) already kept, not run again" if len(todo) < repeats else ""), out)
    # The caps a run would stop at, as every dry run prints them.
    say(start_line(model, effort, workers=1), out)
    say("DRY RUN: no session run, nothing sent, nothing written but this run's log.", out)
    return 0


def report_only(cfg: Config, name: str, out: Optional[TextIO] = None) -> int:
    """Rebuild the agreement report from the saved proposals and transcripts; no session. Under the library
    lock, as a run writes the same consolidate_report.md and proposals: a rebuild while a run goes on would read
    a half-written repeat or be overwritten by the run's own report."""
    out = out or sys.stdout
    try:
        check_name(name)
    except PlanError as exc:
        alert(f"{exc}", out)
        return 1
    root = cfg.data_dir / "experiments" / name
    if not root.is_dir() or not any(root.glob("*/proposals.*.yaml")):
        alert(f"No consolidate proposals in {root}; nothing written", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"experiment consolidate {name} report", lambda m: say(f"{m}", out)):
            show_report(root, write_report(root), out)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    return 0


# What a build wrote before parts.tsv existed, review.tsv last. Experiments built then keep their inputs frozen.
_BEFORE_PARTS = (VOCABULARY, DOSSIER, DECISIONS, REJECTED, REVIEW)


def _built(inputs: Path) -> bool:
    """Whether the frozen inputs are whole. parts.tsv is written last, so a build cut short (Ctrl-C) has none
    and is built again rather than read by every repeat. A folder from before parts.tsv, with all five of the
    files a build wrote then, is whole too: rebuilding it from today's vocabulary would break the comparison with
    the arms already run on it."""
    if (inputs / PARTS).is_file():
        return True
    return all((inputs / name).is_file() for name in _BEFORE_PARTS)


def _run(cfg: Config, root: Path, model: str, effort: str, skill: Path, repeats: int, extractor: Extractor,
         out: TextIO) -> int:
    inputs = root / INPUTS
    if not _built(inputs):
        shutil.rmtree(inputs, ignore_errors=True)
        try:
            # Built once, before any session, and never rebuilt: every repeat and arm reads the same files.
            sizes = build_inputs(cfg, inputs, None)
        except (InputError, StoreError) as exc:
            shutil.rmtree(inputs, ignore_errors=True)
            alert(f"{exc}; nothing written", out)
            return 1
        say("Inputs built once:\n" + "\n".join(size_lines(sizes)), out)
    arm = arm_name(model, effort, skill)
    folder = root / arm
    folder.mkdir(parents=True, exist_ok=True)
    say(f"Experiment {root.name}, arm {arm}: model {model}, effort {effort}, skill {skill_hash(skill)[:8]} "
        f"from {skill}; {repeats} repeats on {inputs}", out)
    run_id = utc_stamp()
    stopped = None
    stop_code = EXIT_STOP   # what a stop exits with: 3 for a usage limit, 2 for a lost login
    failed = 0              # repeats this run tried and could not keep: exit 1, so a rerun is not taken as clean
    for n in range(1, repeats + 1):
        kept = folder / f"proposals.{n}.yaml"
        if kept.exists():
            continue
        # Each session starts only under the experiment caps (-H and -W over them for one run).
        why = sessions.usage_stop()
        if why:
            stopped, stop_code = why, EXIT_LIMIT
            break
        # A spinner while the session runs, then one line for the repeat.
        with progress(None, f"repeat {n} of {repeats}"):
            res = run_session(inputs, session_tmp(cfg.data_dir) / "experiments" / root.name / f"{arm}.{n}", folder / f"proposals.{n}.log", protected_paths(cfg),
                              model, effort, extractor, skill)
        # The report reads only what slimming keeps (usage, tools used).
        slim_after_session(folder / f"proposals.{n}.log", cfg.keep_full_transcripts)
        taken = take_parts(res.parts, res.part_names)
        _keep_parts(folder / f"parts.{n}", res)
        if res.outcome == OK and taken.taken:
            kept.write_text(kept_text(res, taken), encoding="utf-8")
        elif res.outcome not in (USAGE_LIMIT, AUTH):
            failed += 1
        item(f"{res.outcome:<14} repeat {n}  {duration(res.seconds)}" + (f"  ({res.reason})" if res.reason else ""), out,
             problem=res.outcome != OK)
        if res.setup_warning:
            logger.warning("repeat %d: the session loaded the user's own setup: %s", n, res.setup_warning)
        if res.tool_warning:
            logger.warning("repeat %d: %s", n, res.tool_warning)
        with (root / MANIFEST).open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"ts": utc_iso(), "run_id": run_id, "arm": arm, "repeat": n, "model_requested": model,
                                 "effort": effort, "skill_hash": skill_hash(skill), "skill_dir": str(skill),
                                 "models_served": res.served, "outcome": res.outcome, "reason": res.reason,
                                 "seconds": res.seconds, "tool_warning": res.tool_warning,
                                 "parts_total": taken.total, "parts_written": taken.written,
                                 "parts_taken": taken.taken, **(res.usage or {})}) + "\n")
        if res.outcome == USAGE_LIMIT:
            stopped = f"usage or rate limit at repeat {n}: {res.limit_text}"
            stop_code = EXIT_LIMIT
            break
        if res.outcome == AUTH:
            stopped = login_stop(f"repeat {n}", res.limit_text or "")
            stop_code = EXIT_UNREACHABLE
            break
    shutil.rmtree(session_tmp(cfg.data_dir) / "experiments" / root.name, ignore_errors=True)
    show_report(root, write_report(root), out)
    if stopped:
        alert(f"Stopped: {stopped}. The same command resumes.", out)
        return stop_code
    if failed:
        alert(f"{failed} repeat{'s' if failed != 1 else ''} not kept; the same command tries again.", out)
        return 1
    return 0


def _keep_parts(dest: Path, res: SessionResult) -> None:
    """The part files as the session wrote them, on every outcome, replacing an earlier try of the repeat."""
    shutil.rmtree(dest, ignore_errors=True)
    if not res.parts or res.part_names == [PROPOSALS]:
        return
    dest.mkdir(parents=True)
    for name, text in res.parts:
        (dest / name).write_text(text, encoding="utf-8")


def kept_text(res: SessionResult, taken: TakenParts) -> str:
    """proposals.<n>.yaml: the one file of a skill before 0.2.0 as written; the taken parts' entries as one
    YAML list (parts joined as text need not parse: a `[]` part before a block list does not)."""
    if res.part_names == [PROPOSALS]:
        return res.parts[0][1]
    buf = io.StringIO()
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    yaml.dump(taken.entries, buf)
    return f"# parts {len(taken.taken)} of {taken.total} taken: {', '.join(taken.taken)}\n" + buf.getvalue()


def show_report(root: Path, text: str, out: TextIO) -> None:
    """Where the report is; the whole report, its agreement tables included, with --verbose."""
    con = current()
    if con is None or con.verbose:
        say(text.rstrip(), out)
    else:
        tables = sum(1 for line in text.splitlines() if line.startswith("## "))
        say(f"Report: {root / REPORT} ({tables} sections; --verbose prints them)", out)
        return
    say(f"Report: {root / REPORT}", out)
