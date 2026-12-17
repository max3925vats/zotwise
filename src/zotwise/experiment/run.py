"""`zotwise experiment run`: repeated extractions, kept apart from the corpus.

Each extraction goes through ingest's own path (`extract_one`: temp copy and repair, confined session,
classification, transcript), told to place its JSON, transcript and temp folder under
<data_dir>/experiments/<NAME>/. Nothing else is written: no out/, no state database rows, no render,
no references, no corpus database, no vault. The library lock is held for the whole run.
"""

import dataclasses
import functools
import json
import logging
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, TextIO, Tuple

from .. import sessions
from ..console import alert, cut, examples, item, progress, result, say, tracked
from ..run_lines import result_line, start_line, usage_line
from ..config import Config
from ..ingest.extract import (STOP_AFTER_FAILURES, AUTH, FAILED, OK, REFUSED, SKIPPED, USAGE_LIMIT, Context, Extractor, Outcome, Pending,
    complete, extract_one, extract_session, run_claude, utc_iso, utc_stamp)
from ..ingest.input_modes import MD, MIXED, PDF
from ..ingest.protected import CHANGED, protected_paths, shown
from ..ingest.queue import Candidate
from ..ingest.summary import TITLE, duration
from ..ingest.transcript import login_stop
from ..lock import LIBRARY, Interrupted, LockHeld, locks, signals_raise
from ..exit_codes import EXIT_LIMIT, EXIT_LOCK, EXIT_OK, EXIT_STOP, EXIT_UNREACHABLE
from ..render.zotero_meta import load_snapshot
from ..sessions import STOP_ALL, STOP_STARTING, Stop, run_pool
from .docling import TOKENS_PER_PDF_PAGE, Markdown, page_count
from .plan import (MANIFEST, MISSING_CLAUDE, Arm, PlanError, check_name, claude_missing, done, make_arm, papers,
                   run_paths)
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)



@dataclass(frozen=True)
class RunOptions:
    name: str
    repeats: int
    items: Optional[List[str]] = None
    collections: Optional[List[str]] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    skill_dir: Optional[Path] = None
    dry_run: bool = False
    input: str = PDF            # the input mode: pdf, md or mixed
    # Sessions at once (over session_workers) and the usage thresholds.
    workers: Optional[int] = None
    five_hour_max: Optional[float] = None
    weekly_max: Optional[float] = None


def _inventory(cfg: Config) -> Dict[str, Any]:
    """The Zotero snapshot (Zotero need not be open); load_snapshot does the checks."""
    load_snapshot(cfg.zotero_out_dir / "inventory.json")
    return json.loads((cfg.zotero_out_dir / "inventory.json").read_text(encoding="utf-8"))


def manifest_line(o: Outcome, key: str, n: int, arm: Arm, run_id: str, workers: int = 1) -> Dict[str, Any]:
    """One extraction: the manifest's fields, the usage fields straight from the session's result event. With more
    than one session at once, `workers` too: seconds are not comparable across worker counts."""
    usage = o.usage or {}
    return {**({"workers": workers} if workers > 1 else {}), "ts": utc_iso(), "run_id": run_id, "item_key": key, "repeat": n, "arm": arm.name,
            "model_requested": arm.model, "effort": arm.effort, "skill_version": arm.skill_version,
            "skill_hash": arm.skill_hash, "skill_dir": str(arm.skill_dir), "models_served": o.served,
            "outcome": o.outcome, "reason": o.reason, "seconds": o.seconds,
            "sha256_zotero": o.sha256_zotero, "sha256_read": o.sha256_read, "pages": o.pages,
            "input_tokens": usage.get("input_tokens"),
            "cache_creation_input_tokens": usage.get("cache_creation_input_tokens"),
            "cache_read_input_tokens": usage.get("cache_read_input_tokens"),
            "output_tokens": usage.get("output_tokens"), "thinking_tokens": usage.get("thinking_tokens"),
            "turns": usage.get("num_turns"), "cost_usd": usage.get("total_cost_usd"), "tool_warning": o.tool_warning,
            # The input modes; a line without them reads as `pdf`.
            "input": arm.input, "skill_name": arm.skill, "md_sha256": o.md_sha256, "md_lines": o.md_lines,
            **({"pdf_pages_read": o.pdf_pages_read} if arm.input == MIXED else {})}


def _plan_text(arm: Arm, chosen: List[Candidate], left: Dict[str, str], repeats: int, root: Path,
               name: str, markdown: Optional[Dict[str, Markdown]] = None) -> str:
    total = len(chosen) * repeats
    have = sum(done(root, arm, c.item_key, n) for n in range(1, repeats + 1) for c in chosen)
    lines = [f"Experiment {name}, arm {arm.name}: input {arm.input}, model {arm.model}, effort {arm.effort}, "
             f"skill {arm.skill} {arm.skill_version} ({arm.skill_hash[:8]}{', pinned copy' if arm.pinned else ''}) "
             f"from {arm.skill_dir}",
             f"{len(chosen)} papers x {repeats} repeats = {total} extractions; {have} already done, {total - have} to run",
             "Order: repeat 1 for every paper, then repeat 2, and so on"]
    lines += cut([f"  {i:>3}. {c.item_key}  {c.title[:80]}" for i, c in enumerate(chosen, 1)])
    if markdown is not None:
        lines += _estimate_lines(arm, chosen, markdown)
    if left:
        lines.append("Left out: " + examples([f"{k} ({why})" for k, why in left.items()]))
    return "\n".join(lines)


def _estimate_lines(arm: Arm, chosen: List[Candidate], markdown: Dict[str, Markdown]) -> List[str]:
    """The input each session gets and an estimate of its tokens, stated as an estimate."""
    lines = [f"Input per paper (estimate: Markdown characters / 4; a PDF page {TOKENS_PER_PDF_PAGE} tokens, "
             "text and image; the skill and the session's own turns are not counted):"]
    total = 0
    rows: List[str] = []
    for c in chosen:
        pages = page_count(c.pdf_path)
        pdf_tokens = (pages or 0) * TOKENS_PER_PDF_PAGE
        md = markdown.get(c.item_key)
        parts = [f"PDF {pages if pages is not None else '?'} pages"]
        if md is not None:
            parts.insert(0, f"Markdown {md.name} ({md.size:,} bytes, about {md.tokens:,} tokens"
                         + (f", {md.markers} page markers" if md.markers is not None else "") + ")")
        if arm.input == MD:
            tokens, note = (md.tokens if md else 0), "the PDF is not given"
        elif arm.input == MIXED:
            tokens, note = (md.tokens if md else 0), f"plus the PDF pages it opens, at most {pdf_tokens:,}"
        else:
            tokens, note = pdf_tokens, "every page"
        total += tokens
        rows.append(f"       {c.item_key}: {'; '.join(parts)}; about {tokens:,} tokens, {note}")
    lines += cut(rows, indent="       ")
    lines.append(f"Estimated paper input over all sessions: about {total:,} tokens per repeat"
                 + (" plus the PDF pages opened" if arm.input == MIXED else ""))
    return lines


def run_experiment(cfg: Config, opts: RunOptions, extractor: Extractor = run_claude,
                   out: Optional[TextIO] = None) -> int:
    out = out or sys.stdout
    try:
        name = check_name(opts.name)
        arm = make_arm(opts.model or cfg.model or "", opts.effort or cfg.effort, opts.skill_dir, opts.input)
        inventory = _inventory(cfg)
        chosen, left, markdown = papers(inventory["items"], inventory.get("collections") or [], opts.items,
                                        opts.collections, opts.input != PDF, cfg.docling_page_marker)
    except (PlanError, OSError, ValueError) as exc:
        alert(f"{exc}; nothing written", out)
        return 1
    if not arm.model:
        alert("No model: config.toml needs `model`, or pass --model; nothing written", out)
        return 1
    if cfg.effort_missing and opts.effort is None:
        say(f"config.toml has no `effort` line: using {cfg.effort}. Add `effort = \"{cfg.effort}\"` to pin it.", out)
    root = cfg.data_dir / "experiments" / name
    say(_plan_text(arm, chosen, left, opts.repeats, root, name,
                   markdown if opts.input != PDF or opts.dry_run else None), out)
    sessions.configure(sessions.settings_for(cfg, "experiment", opts.workers, opts.five_hour_max, opts.weekly_max))
    say(start_line(arm.model, arm.effort), out)
    if opts.dry_run:
        if sessions.current().workers > 1:
            say("The manifest records the workers, as seconds are not comparable across worker counts", out)
        say("DRY RUN: nothing written but this run's log.", out)
        # An empty plan is the same answer with or without -n, so a check before a run sees what the run would.
        return 0 if chosen else 1
    if not chosen:
        return 1
    if claude_missing(extractor):
        alert(MISSING_CLAUDE, out)
        return EXIT_UNREACHABLE
    try:
        with signals_raise(), locks(cfg.data_dir, (LIBRARY,), f"experiment {name}", lambda m: say(m, out)):
            return _run(cfg, arm, chosen, opts.repeats, root, extractor, out,
                        {k: m.path for k, m in markdown.items()})
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    except KeyboardInterrupt:
        alert("Interrupted (Ctrl-C); finished extractions kept, the same command resumes.", out)
        return 130
    except Interrupted as exc:
        alert(f"Interrupted ({exc}); finished extractions kept, the same command resumes.", out)
        return 128 + exc.signum


def _run(cfg: Config, arm: Arm, chosen: List[Candidate], repeats: int, root: Path, extractor: Extractor,
         out: TextIO, md_paths: Optional[Dict[str, str]] = None) -> int:
    run_id = utc_stamp()
    tmp_root = session_tmp(cfg.data_dir) / "experiments" / root.name
    # Temp folders of an earlier, killed run of this experiment: no one else uses them while we hold the lock.
    shutil.rmtree(tmp_root, ignore_errors=True)
    (root / arm.name).mkdir(parents=True, exist_ok=True)
    base = Context(run_id=run_id, data_dir=cfg.data_dir, version=arm.skill_version, model=arm.model,
                   extractor=extractor, effort=arm.effort, skill_dir=arm.skill_dir, tmp_root=tmp_root,
                   protected=protected_paths(cfg), input_mode=arm.input, md_paths=md_paths or {},
                   skill_name=arm.skill, keep_full_transcripts=cfg.keep_full_transcripts)
    counts: Dict[str, int] = {}
    state = {"consecutive": 0}
    stopped: Optional[str] = None
    capped = False   # the task's caps stopped the run before a session (no session hit the limit itself)
    settings = sessions.current()
    # Repeat-major: repeat 1 for every paper, then repeat 2, so a stopped run leaves balanced data.
    todo = [(n, c) for n in range(1, repeats + 1) for c in chosen]

    def ctx_for(n: int) -> Context:
        if settings.workers <= 1:
            return dataclasses.replace(base, places=functools.partial(_places, root, arm, n))
        # Two repeats of one paper may run at once, so each repeat and paper has its own temp folder.
        return dataclasses.replace(base, places=functools.partial(_places, root, arm, n), tmp_root=tmp_root / f"r{n}",
                                   item_tmp=True)

    def record(n: int, c: Candidate, o: Outcome) -> Optional[str]:
        counts[o.outcome] = counts.get(o.outcome, 0) + 1
        reason = f"  ({o.reason})" if o.reason and o.outcome != OK else ""
        item(f"{o.outcome:<14} {c.item_key}  repeat {n}  {c.title[:TITLE]}  {duration(o.seconds)}{reason}", out,
             problem=o.outcome != OK)
        if o.setup_warning:
            logger.warning("%s repeat %d: the session loaded the user's own setup: %s", c.item_key, n,
                           o.setup_warning)
        if o.tool_warning:
            logger.warning("%s repeat %d: %s", c.item_key, n, o.tool_warning)
        # A session that never reached the model for want of a login is no data point.
        if o.outcome not in (SKIPPED, AUTH):
            with (root / MANIFEST).open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(manifest_line(o, c.item_key, n, arm, run_id, settings.workers),
                                    ensure_ascii=False) + "\n")
        why = _stop(o, state["consecutive"])
        if o.outcome == FAILED:
            state["consecutive"] += 1
        elif o.outcome not in (SKIPPED, REFUSED):
            # A refusal is about one paper, not the pipeline: it neither counts toward the stop nor breaks a run of
            # failures.
            state["consecutive"] = 0
        return why

    try:
        # A bar over the sessions left, one line per finished session.
        left = [(n, c) for n, c in todo if not done(root, arm, c.item_key, n)]
        if settings.pooled:
            def finished(job: Tuple[int, Candidate], result: Tuple[Outcome, Pending]) -> Optional[Stop]:
                bar.advance()
                why = record(job[0], job[1], complete(*result))
                if why is None:
                    return None
                return Stop(STOP_ALL if result[0].protected_changed else STOP_STARTING, why)

            with progress(len(left), "sessions") as bar:
                pool = run_pool(left, lambda job: extract_session(job[1], ctx_for(job[0])), finished,
                                settings.workers, settings.usage_check())
            stopped = pool.stopped
            capped = pool.usage_stopped
        else:
            for n, c in tracked(left, "sessions", lambda t: f"{t[1].item_key} repeat {t[0]}  {t[1].title[:TITLE]}"):
                # The task's caps before each session, as the pool checks them.
                stopped = sessions.usage_stop()
                if stopped:
                    capped = True
                    break
                stopped = record(n, c, extract_one(c, ctx_for(n)))
                if stopped:
                    break
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    say(f"Experiment run {run_id}: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to run")
        + f". Stopped early: {stopped or 'no'}", out)
    if (usage := usage_line(cfg.data_dir)) is not None:
        say(usage, out)
    result(result_line((", ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "nothing to run")
                       + (f"; stopped: {stopped}" if stopped else ""), cfg.data_dir), out)
    if counts.get(AUTH):
        return EXIT_UNREACHABLE     # not logged in, as for a missing `claude`
    if stopped and (capped or counts.get(USAGE_LIMIT)):
        return EXIT_LIMIT           # a cap or a usage limit: the same command resumes once usage allows
    # A refused session is no failure for the stop rule, but the run is not clean: a script or the app reads the
    # exit code alone, and every experiment arm exits 1 when any unit failed or was refused.
    return EXIT_STOP if stopped or counts.get(FAILED) or counts.get(REFUSED) else EXIT_OK



def _places(root: Path, arm: Arm, n: int, key: str) -> Tuple[Path, Path]:
    return run_paths(root, arm, key, n)


def _stop(o: Outcome, consecutive: int) -> Optional[str]:
    """Ingest's stop rules: a usage or rate limit, no login, a session that changed out/, or 3 consecutive
    failures."""
    if o.outcome == USAGE_LIMIT:
        return f"usage or rate limit at {o.item_key}: {o.limit_text}"
    if o.outcome == AUTH:
        return login_stop(o.item_key, o.limit_text or "")
    if o.protected_changed:
        return f"{CHANGED} of {o.item_key}; check {shown(o.protected_changed)}"
    if o.outcome == FAILED and consecutive + 1 >= STOP_AFTER_FAILURES:
        return f"{STOP_AFTER_FAILURES} consecutive failures"
    return None
