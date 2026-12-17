"""`zotwise experiment equations`: repeated equations fill sessions on the null
equations of named items, whatever the store says. Nothing is stored.

The inputs are built once per experiment, into <data_dir>/experiments/<NAME>/equations-inputs/ (one folder per
session, batched as a production run, and due.json recording the equations and those left out for no page or
no PDF), and every repeat of every arm reads that same copy. Each repeat's entries, from all its sessions, go to
<arm>/equations.<n>.yaml with the session transcripts beside it; a line per session goes to
equations_manifest.jsonl. A repeat with a kept file is skipped, so the same command resumes after a stop. The
run ends with equations_report.md (equations_report.py), compared with `--reference` when given. Takes the library lock.
"""

import json
import shutil
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, List, Optional, Sequence, TextIO

from .. import sessions
from ..config import Config
from ..console import alert, item, progress, say
from ..equations.checks import OutputUnreadable, parse_output
from ..eligibility import corpus_paths
from ..equations.due import Due, DueError, attachments, corpus_records, pdf_for, record_nulls, storage_dir
from ..equations.inputs import batches, write_batch
from ..equations.pages import PageRenderer, ToolMissing, pdftoppm_renderer
from ..equations.session import AUTH, EQUATIONS_SKILL_DIR, OK, USAGE_LIMIT, run_session
from ..ingest.extract import Extractor, run_claude, utc_iso, utc_stamp
from ..ingest.protected import protected_paths
from ..ingest.summary import duration
from ..ingest.transcript import login_stop
from ..lock import LIBRARY, Held, LockHeld, locks
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_STOP, EXIT_UNREACHABLE
from ..batch_api import ApiRun, BatchStore, api_run, with_total
from ..logs.slim import slim_after_session
from ..render.errors import RenderError
from . import skill_arms as arms
from .equations_report import DUE, INPUTS, MANIFEST, REPORT, UNREADABLE, write_report
from .plan import MISSING_CLAUDE, PlanError, check_name, claude_missing, skill_hash
from .summaries import _dump, sessions_line
from ..run_lines import start_line
from ..session_tmp import session_tmp



@dataclass(frozen=True)
class EquationsOptions:
    name: str
    keys: Sequence[str]
    repeats: int = 1
    model: Optional[str] = None
    effort: Optional[str] = None
    skill_dir: Optional[Path] = None
    reference: Optional[Path] = None
    # `batch_api` runs an `api-` arm on the Batch API (skill_arms.py), one request per paper.
    route: str = "subscription"
    usd_total: Optional[float] = None
    dry_run: bool = False


def arm_name(model: str, effort: str, skill: Path) -> str:
    """<model>_<effort>, plus _<first 8 of the skill hash> unless the skill is the pinned copy."""
    h = skill_hash(skill)
    pinned = (EQUATIONS_SKILL_DIR / "SKILL.md").is_file() and h == skill_hash(EQUATIONS_SKILL_DIR)
    return f"{model}_{effort}" + ("" if pinned else f"_{h[:8]}")


def _build_inputs(cfg: Config, inputs: Path, keys: Sequence[str], render: PageRenderer) -> List[str]:
    """Every null equation of the named items, whatever the store holds; raises DueError."""
    records = corpus_records(cfg, keys)
    no_snapshot = _no_snapshot(cfg)
    atts, storage = attachments(cfg.state_path), storage_dir(cfg)
    due: List[Due] = []
    skipped: List[Any] = []
    for key, record in records.items():
        # Without the Zotero snapshot a held-out paper cannot be told apart, and its current PDF may not be the
        # one its equations were read from: no PDF is read for anyone until the snapshot is back.
        pdf = None if no_snapshot else pdf_for(storage, atts.get(key))
        for eq in record_nulls(key, record):
            why = "no page" if eq.page is None else ("no PDF" if pdf is None else None)
            if why or pdf is None:
                skipped.append({"id": eq.id, "label": eq.label, "why": why})
            else:
                due.append(Due(eq, pdf))
    head = [f"  No Zotero snapshot, so every equation counts as having no PDF until it is back ({no_snapshot})"] \
        if no_snapshot else []
    if not due:
        # Kept inputs are never rebuilt, so inputs with nothing in them would hold the experiment empty for good.
        raise DueError("\n".join(["no equation of these items can be transcribed", *head, _left_out(skipped)]))
    lines: List[str] = []
    rows: List[Any] = []
    for i, group in enumerate(batches(due), 1):
        written = write_batch(inputs / f"batch-{i}", group, render)
        skipped += [{"id": d.eq.id, "label": d.eq.label, "why": f"page not rendered: {why}"}
                    for d, why in written.page_failed]
        rows += [{"id": d.eq.id, "item_key": d.eq.item_key, "position": d.eq.position, "label": d.eq.label,
                  "page": d.eq.page, "batch": i} for d in written.given]
        lines.append(f"  session {i}: {len(written.given)} equations, {written.pages} pages")
    record = {"batches": len(lines), "keys": sorted(records), "equations": rows, "skipped": skipped}
    (inputs / DUE).write_text(json.dumps(record, indent=1, ensure_ascii=False), encoding="utf-8")
    return head + lines + ([_left_out(skipped)] if skipped else [])


def _left_out(skipped: List[Any]) -> str:
    return f"  left out: {len(skipped)} (" + "; ".join(f"{s['id']} {s['why']}" for s in skipped) + ")"


def _no_snapshot(cfg: Config) -> str:
    """Why the Zotero snapshot cannot be read, or "" when it can."""
    try:
        corpus_paths(cfg)
    except RenderError as exc:
        return str(exc)
    return ""


def run_equations_experiment(cfg: Config, opts: EquationsOptions, extractor: Extractor = run_claude,
                             out: Optional[TextIO] = None, renderer: Optional[PageRenderer] = None,
                             api: Optional[ApiRun] = None) -> int:
    out = out or sys.stdout
    try:
        name = check_name(opts.name)
    except PlanError as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    skill = (opts.skill_dir or EQUATIONS_SKILL_DIR).expanduser().resolve()
    if not (skill / "SKILL.md").is_file():
        alert(f"{skill} has no SKILL.md: pass --skill-dir with the lab's transcribe-equations folder; nothing written",
              out)
        return 1
    if opts.reference is not None and not opts.reference.expanduser().is_file():
        alert(f"--reference {opts.reference}: no such file; nothing written", out)
        return 1
    model, effort = opts.model or cfg.equations_model, opts.effort or cfg.equations_effort
    root = cfg.data_dir / "experiments" / name
    if opts.route == arms.ROUTE:
        return _api_arm(cfg, root, opts, model, effort, skill, out, renderer, api)
    if opts.dry_run:
        return _plan(cfg, root, opts, model, effort, skill, out, renderer)
    if claude_missing(extractor):
        alert(MISSING_CLAUDE, out)
        return EXIT_UNREACHABLE
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    try:
        with locks(cfg.data_dir, (LIBRARY,), f"experiment equations {name}", lambda m: say(f"{m}", out)):
            return _run(cfg, root, opts, model, effort, skill, extractor, out, renderer)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK


def _api_arm(cfg: Config, root: Path, opts: EquationsOptions, model: str, effort: str, skill: Path, out: TextIO,
             renderer: Optional[PageRenderer], api: Optional[ApiRun]) -> int:
    """The `api-` arm over the experiment's own inputs, one request per paper (in a temporary folder
    for a dry run, which writes nothing)."""
    api = with_total(api or api_run(cfg, opts.usd_total), opts.usd_total)
    arm = arms.arm_name(arm_name(model, effort, skill))
    folder = root / arm

    def body(inputs: Path, held: Optional[Held]) -> int:
        units = arms.equations_units(inputs)
        waiting = BatchStore(root, f"equations-{arm}").pending_ids()
        reqs = [r for r in arms.requests("equations", units, skill, model, effort, opts.repeats,
                                         '/transcribe-equations "inputs" out="equations.yaml"', 4000,
                                         arms.kept(folder, "equations"))
                if r.custom_id not in waiting]
        say(f"Experiment {root.name}, arm {arm} (Batch API): model {model}, effort {effort}, prompt "
            f"{arms.system_hash('equations', skill)[:8]}; {len(units)} papers, {opts.repeats} repeats", out)
        code = arms.run_arm("equations", root, arm, reqs, api, opts.dry_run, held, parse_output, _dump, "paper", out,
                            len(units), opts.repeats)
        if not opts.dry_run and any(folder.glob("equations.*.yaml")):
            _show_report(root, opts, out)
        return code

    try:
        # The renderer (pdftoppm) is looked for only when inputs are to be built: kept inputs need no page drawn.
        if opts.dry_run:
            if (root / INPUTS / DUE).is_file():
                _kept_inputs(root / INPUTS, opts.keys, out)
                return body(root / INPUTS, None)
            with tempfile.TemporaryDirectory(prefix="zotwise-equations-arm-") as tmp:
                lines = _build_inputs(cfg, Path(tmp), opts.keys, renderer or pdftoppm_renderer())
                say("Inputs (built in a temporary folder for the plan):\n" + "\n".join(lines), out)
                return body(Path(tmp), None)
        cfg.data_dir.mkdir(parents=True, exist_ok=True)
        with Held(cfg.data_dir, (LIBRARY,), f"experiment equations {root.name}", lambda m: say(f"{m}", out)) as held:
            if not (root / INPUTS / DUE).is_file():
                shutil.rmtree(root / INPUTS, ignore_errors=True)
                lines = _build_inputs(cfg, root / INPUTS, opts.keys, renderer or pdftoppm_renderer())
                say("Inputs built once:\n" + "\n".join(lines), out)
            else:
                _kept_inputs(root / INPUTS, opts.keys, out)
            return body(root / INPUTS, held)
    except (DueError, ToolMissing) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK


def _run(cfg: Config, root: Path, opts: EquationsOptions, model: str, effort: str, skill: Path,
         extractor: Extractor, out: TextIO, renderer: Optional[PageRenderer]) -> int:
    inputs = root / INPUTS
    if not (inputs / DUE).is_file():
        try:
            render = renderer or pdftoppm_renderer()
            # Built once, before any session, and never rebuilt: every repeat and arm reads the same files.
            shutil.rmtree(inputs, ignore_errors=True)
            lines = _build_inputs(cfg, inputs, opts.keys, render)
        except (DueError, ToolMissing) as exc:
            shutil.rmtree(inputs, ignore_errors=True)
            alert(f"{exc}; nothing written", out)
            return 1
        say("Inputs built once:\n" + "\n".join(lines), out)
    else:
        _kept_inputs(inputs, opts.keys, out)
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
        kept = folder / f"equations.{n}.yaml"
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
            with progress(None, f"repeat {n} of {opts.repeats}, session {b} of {n_batches}"):
                res = run_session(inputs / f"batch-{b}", session_tmp(cfg.data_dir) / "experiments" / root.name / f"{arm}.{n}.{b}",
                                  folder / f"equations.{n}.{b}.log", protected_paths(cfg), model, effort, extractor,
                                  skill)
            # The report reads only what slimming keeps (usage, tools used).
            slim_after_session(folder / f"equations.{n}.{b}.log", cfg.keep_full_transcripts)
            item(f"{res.outcome:<14} repeat {n} session {b}  {duration(res.seconds)}"
                 + (f"  ({res.reason})" if res.reason else ""), out, problem=res.outcome != OK)
            _manifest(root, run_id, arm, n, b, model, effort, skill, res)
            if res.outcome == USAGE_LIMIT:
                stopped = f"usage or rate limit at repeat {n} session {b}: {res.limit_text}"
                stop_code = EXIT_LIMIT
                break
            if res.outcome == AUTH:
                stopped = login_stop(f"repeat {n} session {b}", res.limit_text or "")
                stop_code = EXIT_UNREACHABLE
                break
            if res.outcome != OK:
                ok = False
                continue
            try:
                entries += parse_output(res.proposals or "")
            except OutputUnreadable as exc:
                alert(f"repeat {n} session {b}: {exc}", out)
                ok = False
        if stopped:
            break
        if ok:
            kept.write_text(_dump(entries), encoding="utf-8")
        else:
            failed.append(n)
    shutil.rmtree(session_tmp(cfg.data_dir) / "experiments" / root.name, ignore_errors=True)
    if any(root.glob("*/equations.*.yaml")):
        _show_report(root, opts, out)
    if stopped:
        alert(f"Stopped: {stopped}. The same command resumes.", out)
        return stop_code
    if failed:
        alert(f"{len(failed)} of {opts.repeats} repeats failed (repeat {', '.join(map(str, failed))}), not kept; "
              "the same command runs them again.", out)
        return 1
    return 0


def _plan(cfg: Config, root: Path, opts: EquationsOptions, model: str, effort: str, skill: Path, out: TextIO,
          renderer: Optional[PageRenderer]) -> int:
    """The session arm's dry run: the inputs (kept, or built in a temporary folder and thrown away) and the
    sessions a run would start. No lock, no session, nothing written but the run's log; `claude` need not be installed."""
    inputs = root / INPUTS
    try:
        if (inputs / DUE).is_file():
            _kept_inputs(inputs, opts.keys, out)
            n_batches = json.loads((inputs / DUE).read_text(encoding="utf-8"))["batches"]
        else:
            with tempfile.TemporaryDirectory(prefix="zotwise-equations-plan-") as tmp:
                lines = _build_inputs(cfg, Path(tmp), opts.keys, renderer or pdftoppm_renderer())
                n_batches = json.loads((Path(tmp) / DUE).read_text(encoding="utf-8"))["batches"]
            say("Inputs (built in a temporary folder for the plan):\n" + "\n".join(lines), out)
    except (DueError, ToolMissing) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    arm = arm_name(model, effort, skill)
    say(_arm_line(root, arm, model, effort, skill, opts.repeats, n_batches), out)
    say(sessions_line(root / arm, "equations", opts.repeats, n_batches, "input folder"), out)
    # The caps a run would stop at, as every dry run prints them.
    say(start_line(model, effort, workers=1), out)
    say("DRY RUN: no session started, nothing written but this run's log.", out)
    return 0


def _arm_line(root: Path, arm: str, model: str, effort: str, skill: Path, repeats: int, n_batches: int) -> str:
    return (f"Experiment {root.name}, arm {arm}: model {model}, effort {effort}, skill {skill_hash(skill)[:8]} "
            f"from {skill}; {repeats} repeats of {n_batches} session(s)")


def _kept_inputs(inputs: Path, keys: Sequence[str], out: TextIO) -> None:
    if keys:
        say(f"Inputs already built in {inputs}: the keys named now are not used (the experiment keeps its own)", out)


def _show_report(root: Path, opts: EquationsOptions, out: TextIO) -> None:
    text = write_report(root, opts.reference.expanduser() if opts.reference else None)
    say("\n".join(line for line in text.splitlines() if line.startswith(("## ", "Matches", UNREADABLE))), out)
    say(f"Report: {root / REPORT}", out)


def _manifest(root: Path, run_id: str, arm: str, n: int, b: int, model: str, effort: str, skill: Path,
              res: Any) -> None:
    row = {"ts": utc_iso(), "run_id": run_id, "arm": arm, "repeat": n, "batch": b, "model_requested": model,
           "effort": effort, "skill_hash": skill_hash(skill), "skill_dir": str(skill), "models_served": res.served,
           "outcome": res.outcome, "reason": res.reason, "seconds": res.seconds, "tool_warning": res.tool_warning,
           **(res.usage or {})}
    with (root / MANIFEST).open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row) + "\n")
