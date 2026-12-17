"""`zotwise experiment summaries`: repeated summaries sessions on named concepts.

Both parts are due for every named concept. The inputs are built once per experiment, into
<data_dir>/experiments/<NAME>/summaries-inputs/ (one folder per batch, batched as a production run, and
due.json recording what was due), and every repeat of every arm reads that same copy. Each repeat's entries,
from all its batches, go to <arm>/summaries.<n>.yaml with the batch transcripts beside it; a line per session
goes to summaries_manifest.jsonl. Nothing is stored. A repeat with a kept file is skipped, so the same command
resumes after a stop. The run ends with the report (summaries_report.py). Takes the library lock.
"""

import io
import json
import logging
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO

from ruamel.yaml import YAML

from .. import sessions
from ..config import Config
from ..console import alert, current, item, progress, say
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.protected import protected_paths
from ..ingest.summary import duration
from ..lock import LIBRARY, Held, LockHeld, locks
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from ..batch_api import ApiRun, BatchStore, api_run, with_total
from . import skill_arms as arms
from ..logs.slim import slim_after_session
from ..summaries.checks import OutputUnreadable, parse_output
from ..summaries.due import EXPLICIT, Due, DueError, order, tier
from ..summaries.inputs import batches, build, write_batch
from ..summaries.library import LibraryError, load_library
from ..summaries.session import AUTH, OK, SUMMARIES_SKILL_DIR, USAGE_LIMIT, run_session
from ..ingest.transcript import login_stop
from ..summaries.store import Current
from .plan import MISSING_CLAUDE, PlanError, check_name, claude_missing, skill_hash
from .summaries_report import DUE, INPUTS, MANIFEST, REPORT, write_report
from ..run_lines import start_line
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class SummariesOptions:
    name: str
    concepts: Sequence[str]
    repeats: int = 1
    model: Optional[str] = None
    effort: Optional[str] = None
    skill_dir: Optional[Path] = None
    # `batch_api` runs an `api-` arm on the Batch API (skill_arms.py); --usd-total caps it; --dry-run
    # prices it and sends nothing.
    route: str = "subscription"
    usd_total: Optional[float] = None
    dry_run: bool = False


def arm_name(model: str, effort: str, skill: Path) -> str:
    """<model>_<effort>, plus _<first 8 of the skill hash> unless the skill is the pinned copy."""
    h = skill_hash(skill)
    pinned = (SUMMARIES_SKILL_DIR / "SKILL.md").is_file() and h == skill_hash(SUMMARIES_SKILL_DIR)
    return f"{model}_{effort}" + ("" if pinned else f"_{h[:8]}")


def _due(cfg: Config, names: Sequence[str]) -> tuple:
    """Every named concept with both parts due, and the library. Raises LibraryError or DueError."""
    lib = load_library(cfg)
    chosen, problems = [], []
    for name in names:
        c = lib.by_name(name)
        if c is None:
            problems.append(f"{name!r} is not a concept in concepts.yaml")
        elif c.count < cfg.summary_min_papers:
            problems.append(f"{name!r} has {c.count} paper(s), below summary_min_papers ({cfg.summary_min_papers})")
        elif c not in chosen:
            chosen.append(c)
    if problems:
        raise DueError("; ".join(problems))
    return order([Due(c, EXPLICIT, EXPLICIT, tier(c.count, cfg) or "short") for c in chosen]), lib


def _build_inputs(cfg: Config, inputs: Path, names: Sequence[str]) -> List[str]:
    due, lib = _due(cfg, names)
    groups = batches(build(due, lib, Current()))
    lines = []
    for i, group in enumerate(groups, 1):
        write_batch(inputs / f"batch-{i}", group)
        lines.append(f"  batch {i}: {len(group)} concepts, ~{sum(b.tokens for b in group)} tokens")
    record = {"batches": len(groups), "corpus_keys": sorted(lib.papers),
              "concepts": [{"key": b.due.concept.key, "canonical": b.due.concept.canonical, "slug": b.slug,
                            "papers": list(b.due.concept.papers), "tier": b.due.tier, "batch": i}
                           for i, group in enumerate(groups, 1) for b in group]}
    (inputs / DUE).write_text(json.dumps(record, indent=1, ensure_ascii=False), encoding="utf-8")
    return lines


def run_summaries_experiment(cfg: Config, opts: SummariesOptions, extractor: Extractor = run_claude,
                             out: Optional[TextIO] = None, api: Optional[ApiRun] = None) -> int:
    out = out or sys.stdout
    try:
        name = check_name(opts.name)
    except PlanError as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    skill = (opts.skill_dir or SUMMARIES_SKILL_DIR).expanduser().resolve()
    if not (skill / "SKILL.md").is_file():
        alert(f"{skill} has no SKILL.md: pass --skill-dir with the lab's summarize-concepts folder; nothing written",
              out)
        return 1
    model, effort = opts.model or cfg.summary_model, opts.effort or cfg.summary_effort
    root = cfg.data_dir / "experiments" / name
    if opts.route == arms.ROUTE:
        return _api_arm(cfg, root, opts, model, effort, skill, out, api)
    if opts.dry_run:
        return _plan(cfg, root, opts, model, effort, skill, out)
    if claude_missing(extractor):
        alert(MISSING_CLAUDE, out)
        return EXIT_UNREACHABLE
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"experiment summaries {name}", lambda m: say(f"{m}", out)):
            return _run(cfg, root, opts, model, effort, skill, extractor, out)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK


def _api_arm(cfg: Config, root: Path, opts: SummariesOptions, model: str, effort: str, skill: Path, out: TextIO,
             api: Optional[ApiRun]) -> int:
    """The `api-` arm over the experiment's own inputs (built now when missing; in a temporary folder
    for a dry run, which writes nothing)."""
    api = with_total(api or api_run(cfg, opts.usd_total), opts.usd_total)
    arm = arms.arm_name(arm_name(model, effort, skill))
    folder = root / arm

    def body(inputs: Path, held: Optional[Held]) -> int:
        units = arms.summaries_units(inputs)
        waiting = BatchStore(root, f"summaries-{arm}").pending_ids()
        reqs = [r for r in arms.requests("summaries", units, skill, model, effort, opts.repeats,
                                         '/summarize-concepts "inputs" out="summaries.yaml"', 4000,
                                         arms.kept(folder, "summaries"))
                if r.custom_id not in waiting]
        say(f"Experiment {root.name}, arm {arm} (Batch API): model {model}, effort {effort}, prompt "
            f"{arms.system_hash('summaries', skill)[:8]}; {len(units)} concepts, {opts.repeats} repeats", out)
        code = arms.run_arm("summaries", root, arm, reqs, api, opts.dry_run, held, parse_output, _dump, "concept",
                            out, len(units), opts.repeats)
        if not opts.dry_run and any(folder.glob("summaries.*.yaml")):
            show_report(root, write_report(root), out)
        return code

    try:
        if opts.dry_run:
            if (root / INPUTS / DUE).is_file():
                _kept_inputs(root / INPUTS, opts.concepts, out)
                return body(root / INPUTS, None)
            with tempfile.TemporaryDirectory(prefix="zotwise-summaries-arm-") as tmp:
                lines = _build_inputs(cfg, Path(tmp), opts.concepts)
                say("Inputs (built in a temporary folder for the plan):\n" + "\n".join(lines), out)
                return body(Path(tmp), None)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        with Held(cfg.data_dir, (LIBRARY,), f"experiment summaries {root.name}", lambda m: say(f"{m}", out)) as held:
            if not (root / INPUTS / DUE).is_file():
                shutil.rmtree(root / INPUTS, ignore_errors=True)
                say("Inputs built once:\n" + "\n".join(_build_inputs(cfg, root / INPUTS, opts.concepts)), out)
            else:
                _kept_inputs(root / INPUTS, opts.concepts, out)
            return body(root / INPUTS, held)
    except (LibraryError, DueError) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK


def report_only(cfg: Config, name: str, out: Optional[TextIO] = None) -> int:
    """Rebuild the report from the saved files; no session. Under the library lock, as a run writes the same
    summaries_report.md and repeat files: a rebuild while a run goes on would read a half-written repeat."""
    out = out or sys.stdout
    try:
        check_name(name)
    except PlanError as exc:
        alert(f"{exc}", out)
        return 1
    root = cfg.data_dir / "experiments" / name
    if not (root / INPUTS / DUE).is_file() or not any(root.glob("*/summaries.*.yaml")):
        alert(f"No summaries repeats in {root}; nothing written", out)
        return 1
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"experiment summaries {name} report", lambda m: say(f"{m}", out)):
            show_report(root, write_report(root), out)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    return 0


def _plan(cfg: Config, root: Path, opts: SummariesOptions, model: str, effort: str, skill: Path,
          out: TextIO) -> int:
    """The session arm's dry run: the inputs (kept, or built in a temporary folder and thrown away) and the
    sessions a run would start. No lock, no session, nothing written; `claude` need not be installed."""
    inputs = root / INPUTS
    try:
        if (inputs / DUE).is_file():
            _kept_inputs(inputs, opts.concepts, out)
            n_batches = json.loads((inputs / DUE).read_text(encoding="utf-8"))["batches"]
        else:
            with tempfile.TemporaryDirectory(prefix="zotwise-summaries-plan-") as tmp:
                lines = _build_inputs(cfg, Path(tmp), opts.concepts)
                n_batches = json.loads((Path(tmp) / DUE).read_text(encoding="utf-8"))["batches"]
            say("Inputs (built in a temporary folder for the plan):\n" + "\n".join(lines), out)
    except (LibraryError, DueError) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    arm = arm_name(model, effort, skill)
    say(_arm_line(root, arm, model, effort, skill, opts.repeats, n_batches), out)
    say(sessions_line(root / arm, "summaries", opts.repeats, n_batches, "batch"), out)
    # The caps a run would stop at, as every dry run prints them.
    say(start_line(model, effort, workers=1), out)
    say("DRY RUN: no session started, nothing written but this run's log.", out)
    return 0


def sessions_line(folder: Path, kind: str, repeats: int, n_batches: int, noun: str) -> str:
    """What a run would start: one session per input folder (`noun`, "batch" or "session") of every repeat
    without a kept `<kind>.<n>.yaml`, as the run skips a kept repeat."""
    todo = [n for n in range(1, repeats + 1) if not (folder / f"{kind}.{n}.yaml").exists()]
    kept = repeats - len(todo)
    head = f"Would start {len(todo) * n_batches} sessions"
    if todo:
        head += f": repeat {', '.join(map(str, todo))}, one per {noun} ({n_batches})"
    return head + (f"; {kept} repeat(s) already kept, not run again" if kept else "")


def _arm_line(root: Path, arm: str, model: str, effort: str, skill: Path, repeats: int, n_batches: int) -> str:
    return (f"Experiment {root.name}, arm {arm}: model {model}, effort {effort}, skill {skill_hash(skill)[:8]} "
            f"from {skill}; {repeats} repeats of {n_batches} batch(es)")


def _kept_inputs(inputs: Path, concepts: Sequence[str], out: TextIO) -> None:
    if concepts:
        say(f"Inputs already built in {inputs}: the concepts named now are not used (the experiment keeps its own)",
            out)


def _run(cfg: Config, root: Path, opts: SummariesOptions, model: str, effort: str, skill: Path,
         extractor: Extractor, out: TextIO) -> int:
    inputs = root / INPUTS
    if not (inputs / DUE).is_file():
        try:
            # Built once, before any session, and never rebuilt: every repeat and arm reads the same files.
            shutil.rmtree(inputs, ignore_errors=True)
            lines = _build_inputs(cfg, inputs, opts.concepts)
        except (LibraryError, DueError) as exc:
            shutil.rmtree(inputs, ignore_errors=True)
            alert(f"{exc}; nothing written", out)
            return 1
        say("Inputs built once:\n" + "\n".join(lines), out)
    else:
        _kept_inputs(inputs, opts.concepts, out)
    n_batches = json.loads((inputs / DUE).read_text(encoding="utf-8"))["batches"]
    arm = arm_name(model, effort, skill)
    folder = root / arm
    folder.mkdir(parents=True, exist_ok=True)
    say(_arm_line(root, arm, model, effort, skill, opts.repeats, n_batches), out)
    run_id = utc_stamp()
    stopped = None
    stop_code = EXIT_STOP   # what a stop exits with: 3 for a usage limit, 2 for a lost login
    failed: List[int] = []  # repeats of this run with a failed session: not kept, so the same command runs them again
    for n in range(1, opts.repeats + 1):
        kept = folder / f"summaries.{n}.yaml"
        if kept.exists():
            continue
        entries: List[Any] = []
        ok = True
        for b in range(1, n_batches + 1):
            # Each session starts only under the experiment caps (-H and -W over them for one run).
            why = sessions.usage_stop()
            if why:
                stopped, stop_code = why, EXIT_LIMIT
                break
            with progress(None, f"repeat {n} of {opts.repeats}, batch {b} of {n_batches}"):
                res = run_session(inputs / f"batch-{b}", session_tmp(cfg.data_dir) / "experiments" / root.name / f"{arm}.{n}.{b}",
                                  folder / f"summaries.{n}.{b}.log", protected_paths(cfg), model, effort, extractor, skill)
            # The report reads only what slimming keeps (usage, tools used).
            slim_after_session(folder / f"summaries.{n}.{b}.log", cfg.keep_full_transcripts)
            item(f"{res.outcome:<14} repeat {n} batch {b}  {duration(res.seconds)}"
                 + (f"  ({res.reason})" if res.reason else ""), out, problem=res.outcome != OK)
            _manifest(root, run_id, arm, n, b, model, effort, skill, res)
            if res.outcome == USAGE_LIMIT:
                stopped = f"usage or rate limit at repeat {n} batch {b}: {res.limit_text}"
                stop_code = EXIT_LIMIT
                break
            if res.outcome == AUTH:
                stopped = login_stop(f"repeat {n} batch {b}", res.limit_text or "")
                stop_code = EXIT_UNREACHABLE
                break
            if res.outcome != OK:
                ok = False
                continue
            try:
                entries += parse_output(res.proposals or "")
            except OutputUnreadable as exc:
                alert(f"repeat {n} batch {b}: {exc}", out)
                ok = False
        if stopped:
            break
        if ok:
            kept.write_text(_dump(entries), encoding="utf-8")
        else:
            failed.append(n)
    shutil.rmtree(session_tmp(cfg.data_dir) / "experiments" / root.name, ignore_errors=True)
    if any(folder.glob("summaries.*.yaml")):
        show_report(root, write_report(root), out)
    if stopped:
        alert(f"Stopped: {stopped}. The same command resumes.", out)
        return stop_code
    if failed:
        alert(f"{len(failed)} of {opts.repeats} repeats failed (repeat {', '.join(map(str, failed))}), not kept; "
              "the same command runs them again.", out)
        return 1
    return 0


def _dump(entries: List[Any]) -> str:
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    yaml.width = 100_000
    yaml.allow_unicode = True
    buf = io.StringIO()
    yaml.dump(entries, buf)
    return buf.getvalue()


def _manifest(root: Path, run_id: str, arm: str, n: int, b: int, model: str, effort: str, skill: Path,
              res: Any) -> None:
    if res.setup_warning:
        logger.warning("repeat %d batch %d: the session loaded the user's own setup: %s", n, b, res.setup_warning)
    if res.tool_warning:
        logger.warning("repeat %d batch %d: %s", n, b, res.tool_warning)
    row: Dict[str, Any] = {"ts": utc_iso(), "run_id": run_id, "arm": arm, "repeat": n, "batch": b,
                           "model_requested": model, "effort": effort, "skill_hash": skill_hash(skill),
                           "skill_dir": str(skill), "models_served": res.served, "outcome": res.outcome,
                           "reason": res.reason, "seconds": res.seconds, "tool_warning": res.tool_warning,
                           **(res.usage or {})}
    with (root / MANIFEST).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")


def show_report(root: Path, text: str, out: TextIO) -> None:
    """Where the report is; the whole report, its tables included, with --verbose."""
    con = current()
    if con is None or con.verbose:
        say(text.rstrip(), out)
    else:
        tables = sum(1 for line in text.splitlines() if line.startswith("## "))
        say(f"Report: {root / REPORT} ({tables} sections; --verbose prints them)", out)
        return
    say(f"Report: {root / REPORT}", out)
