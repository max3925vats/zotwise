"""Ingest with several sessions at once, or with the usage check before each start.

The sessions run on worker threads (`sessions.run_pool`); only this, the parent, writes: a rerun's JSON moved aside
before its paper starts, the JSON moved into out/ (`extract.complete`), the state row and the run log line. Each of
those writes is recorded (`protected.writing`), so it never fails another paper's running session. Starts follow the
queue; paper lines print as papers finish; the report lists papers in queue order.

Stops: a usage limit, a login failure or three consecutive failures (in finish order) start nothing new and let the
running sessions finish; a protected-path change also stops the running sessions: the paper whose session saw it
first fails, and every other paper whose session was running then is skipped with that reason, uncounted (the change
cannot be pinned to one session, so it says nothing about them). A usage threshold reached before a
start ends the run like a usage limit (exit 3); the papers not started stay queued, never counted.

A paper's refusal fallback session (`fallback.IngestFallback`) joins the same pool as a new item once its
refused session is recorded; it never runs beside another session of the same paper.
"""

import logging
import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .. import sessions
from ..console import Console, item, progress
from ..sessions import STOP_ALL, STOP_STARTING, Stop, run_pool
from . import summary
from .fallback import IngestFallback
from .extract import FAILED, MODEL_MISMATCH, OK, REFUSED, SKIPPED, USAGE_LIMIT, WRONG_PDF, AUTH, Context, Outcome, \
    Pending, complete, extract_session
from .protected import CHANGED, shown, writing
from .queue import Candidate
from .report import RunReport
from .transcript import login_stop

logger = logging.getLogger(__name__)

Supersede = Callable[[Path, str], Optional[Path]]
Restore = Callable[[Optional[Path], Path, str, Optional[Outcome], bool], bool]
Record = Callable[[Any, Context, RunReport, Outcome], None]


def extract_parallel(conn: Any, queue: List[Candidate], ctx: Context, report: RunReport, con: Console,
                     settings: sessions.Settings, rerun: Set[str], pdf_changed: Set[str], supersede: Supersede,
                     restore: Restore, record: Record, stop_after: int, fb: Optional[IngestFallback] = None) -> None:
    """The queue through the pool; the stores written here only. `supersede`, `restore` and `record` are the driver's
    own steps for one paper, so a paper is stored exactly as on the one-at-a-time path."""
    ctx = replace(ctx, item_tmp=settings.workers > 1)
    fb = fb or IngestFallback()
    items = list(queue)                 # fallback sessions are appended here, never to the report's queue
    ctx_for: Dict[str, Context] = {}    # the context of each paper's current session
    out_dir = ctx.data_dir / "out" / ctx.version
    written = (out_dir, ctx.data_dir / "state.sqlite", ctx.data_dir / "run_log.jsonl")
    order = {c.item_key: i for i, c in enumerate(queue)}
    superseded: Dict[str, Path] = {}
    state: Dict[str, Any] = {"consecutive": 0, "changed": None, "running": set()}

    with progress(len(queue), "papers") as bar:
        def start(c: Candidate) -> None:
            if c.item_key in rerun:
                with writing(out_dir):
                    moved = supersede(out_dir, c.item_key)
                if moved is not None:
                    superseded[c.item_key] = moved
            ctx_for[c.item_key] = ctx_for.get(c.item_key) or fb.first(ctx, c.item_key)
            state["running"].add(c.item_key)
            bar.active(f"{len(state['running'])} running; latest {c.item_key}  {c.title[:summary.TITLE]}")

        def work(c: Candidate) -> Tuple[Outcome, Pending]:
            return extract_session(c, ctx_for[c.item_key])

        def done(c: Candidate, result: Tuple[Outcome, Pending]) -> Optional[Stop]:
            o, pending = result
            state["running"].discard(c.item_key)
            if state["changed"] is not None and c.item_key != state["changed"][0]:
                # Stopped, or caught in the change, for something another session beside it saw first: nothing
                # about this paper, so it is skipped (uncounted toward a hold) with the reason kept for the report.
                # Its own watch may have seen the same change; that cannot be pinned to it either.
                first, paths = state["changed"]
                o.outcome = SKIPPED
                o.reason = (f"{CHANGED} during this paper's session too ({shown(paths)}, first seen in {first}'s "
                            f"session): it cannot be pinned to one session")
                pending.settle = False      # nothing from a stopped session is kept
            with writing(*written):
                complete(o, pending)
                moved = superseded.pop(c.item_key, None)
                if c.item_key in rerun and (moved is not None or o.outcome == MODEL_MISMATCH):
                    stays = o.outcome == OK or restore(moved, out_dir, c.item_key, o, c.item_key in pdf_changed)
                    if stays and moved is not None:
                        report.superseded.append(f"{c.item_key} -> {moved.parent.name}/{moved.name}")
                report.outcomes.append(o)
                item(summary.paper_line(o, c.title, con.paint), problem=o.outcome != OK)
                used = ctx_for.pop(c.item_key)
                record(conn, used, report, o)
                fb.note(used, o)
            stop = _stop(o, state, stop_after)
            nxt = fb.next_ctx(conn, used, o) if stop is None else None
            if nxt is not None:
                ctx_for[c.item_key] = nxt
                items.append(c)
            else:
                bar.advance()
            return stop

        try:
            result = run_pool(items, work, done, settings.workers, settings.usage_check(), start)
        finally:
            # A session cut off by Ctrl-C, a signal or an error never reached `done`, so its paper's
            # JSON is still aside; it goes back as the one-at-a-time loop's `finally` puts it back.
            _put_back(superseded, out_dir, restore, report, con)
            if ctx.item_tmp:
                # Each paper removed its own folder; the run's folder goes once they all have.
                shutil.rmtree(ctx.paths("x")[0].parent, ignore_errors=True)
    report.outcomes.sort(key=lambda o: order.get(o.item_key, len(order)))
    if result.usage_stopped:
        report.usage_threshold = True
    if result.stopped is not None:
        report.stopped = _stopped_line(result.stopped, state)


def _put_back(superseded: Dict[str, Path], out_dir: Path, restore: Restore, report: RunReport,
              con: Console) -> None:
    """Every rerun JSON still aside goes back with no outcome, as `driver._extract_paper` does when its session
    raised; each one moved is listed in the run report."""
    for key, moved in list(superseded.items()):
        with writing(out_dir):
            restore(moved, out_dir, key, None, False)
        del superseded[key]
        if not moved.exists():
            report.put_back.append(f"{key} <- {moved.parent.name}/{moved.name}")
            con.line(f"{key}: its session was stopped before it ended; the previous JSON is back in out/")


def _stop(o: Outcome, state: Dict[str, Any], stop_after: int) -> Optional[Stop]:
    """Why the run stops starting after this paper (finish order), or None."""
    if o.protected_changed and state["changed"] is None:
        state["changed"] = (o.item_key, o.protected_changed)
        state["pinned_to"] = [o.item_key, *sorted(state["running"])]
        return Stop(STOP_ALL, f"{CHANGED} of {o.item_key}; check {shown(o.protected_changed)}")
    if o.outcome == USAGE_LIMIT:
        return Stop(STOP_STARTING, f"usage or rate limit at {o.item_key}: {o.limit_text}")
    if o.outcome == AUTH:
        return Stop(STOP_STARTING, login_stop(o.item_key, o.limit_text or ""))
    if o.outcome == FAILED:
        state["consecutive"] += 1
        if state["consecutive"] >= stop_after:
            return Stop(STOP_STARTING, f"{stop_after} consecutive failures")
    elif o.outcome not in (SKIPPED, REFUSED, WRONG_PDF):
        state["consecutive"] = 0
    return None


def _stopped_line(reason: str, state: Dict[str, Any]) -> str:
    seen: List[str] = state.get("pinned_to") or []
    if len(seen) > 1:
        return (f"{reason}; sessions running then (cannot be pinned to one session): {seen[0]} failed, skipped "
                f"{', '.join(seen[1:])}")
    return reason
