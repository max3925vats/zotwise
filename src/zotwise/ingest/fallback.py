"""Ingest's refusal fallback. Off unless `extract_refusal_models` is set.

A paper refused on the run's model is retried on it at later runs, as before, until its third refusal holds it there
(the safety check does not always trigger twice on the same paper). With a list set, the run whose refusal holds the
paper then gives it one session on the first listed model it is not held on, at once (after the refused session,
before the next paper), then on the next listed model if that one refuses too. `starts_fallback` is the one place that
says when it starts. A paper already held for refusals on the run's model starts on the first listed model it is not
held on, in plain and auto runs alike.

`ingest --refused` without a named model has no model of its own (`refused_run`): each paper starts on the first
listed model that has not refused it (`selection.refused_start`), and there one refusal, not a hold, is enough to pass
a model over, so no paper is sent back to a model that refused it while another listed one is left.

Each fallback session is an ordinary extraction session or Batch API request on that model: the same skill, checks,
temp folder and page coverage rules; the driver records it with the fallback's model (`model_requested`), so a
refusal there counts on the fallback model and holds stay per model. Claude Code's own switch stays off
(`extract.NO_REFUSAL_FALLBACK`): zotwise starts the new session itself, naming the model.
"""

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Set

from ..refusal_fallback import Model, Round, Tally, next_model, run_rounds
from . import api_route
from . import state as st
from .extract import MODEL_MISMATCH, OK, REFUSED, Context, Outcome
from .queue import Candidate
from .selection import refused_start

__all__ = ["IngestFallback", "extract_api", "redirects", "starts_fallback"]

EXTRACTED_WORD = "extracted"


def starts_fallback(held_on_run_model: bool) -> bool:
    """A refusal on the run's model starts the fallback once it holds the paper there (its
    third). Change the point at which the fallback starts here, and only here."""
    return held_on_run_model


def redirects(holds: Dict[str, List[str]], run_model: str, models: Sequence[Model],
              failure_held: Set[str]) -> Dict[str, Model]:
    """Each paper held for refusals on the run's model, with the first listed model it is not held on. A paper
    held after failures, or held on every listed model, stays held."""
    out: Dict[str, Model] = {}
    for key, held_on in holds.items():
        if run_model not in held_on or key in failure_held:
            continue
        on = set(held_on)
        first = next_model(models, skip=lambda m: m[0] in on)
        if first is not None:
            out[key] = first
    return out


def _done(o: Outcome) -> bool:
    """Extracted: the JSON is kept (a model mismatch keeps it too)."""
    return o.outcome in (OK, MODEL_MISMATCH)


@dataclass
class IngestFallback:
    """One run's fallback: the list in use, the run's own model, the held papers sent straight on, the counts."""

    models: Sequence[Model] = ()
    main: Model = ("", "")
    redirect: Dict[str, Model] = field(default_factory=dict)
    tally: Tally = field(default_factory=Tally)
    extracted: Dict[str, str] = field(default_factory=dict)     # key -> the fallback model that extracted it
    refused_run: bool = False       # --refused over the list: `redirect` holds every paper's first model

    def first(self, ctx: Context, key: str) -> Context:
        """The context of a paper's first session this run: the run's, or its first listed model."""
        to = self.redirect.get(key)
        return ctx if to is None else replace(ctx, model=to[0], effort=to[1])

    def is_fallback(self, ctx: Context) -> bool:
        return bool(self.models) and (ctx.model, ctx.effort) != self.main

    def passed_over(self, conn: Any, key: str, version: str) -> Set[str]:
        """The models a paper is not sent on to: those it is held on, or under `refused_run` all that refused it."""
        if self.refused_run:
            return st.refused_models(conn, version).get(key, set())
        return st.held_models(conn, key, version)

    def below(self, model: str) -> Sequence[Model]:
        """The listed models after `model`, all of them when it is not listed. A run can be given a listed model
        with --model, and its refusals then go down the list, never back up to a model passed over by hand."""
        at = next((i for i, m in enumerate(self.models) if m[0] == model), None)
        return self.models if at is None else self.models[at + 1:]

    def note(self, used: Context, o: Outcome) -> None:
        """Count a session that ran on a fallback model."""
        if not self.is_fallback(used):
            return
        model = (used.model, used.effort)
        self.tally.went(model)
        if _done(o):
            self.tally.stored(model)
            self.extracted[o.item_key] = used.model
        elif o.outcome == REFUSED:
            self.tally.refused_on(model)

    def next_ctx(self, conn: Any, used: Context, o: Outcome) -> Optional[Context]:
        """After a recorded session: the context of the paper's next session this run, or None. A refusal on the run's
        model goes on only once `starts_fallback` says so; a refusal on a fallback model goes on to the next one."""
        if not self.models or o.outcome != REFUSED:
            return None
        if (used.model, used.effort) == self.main and \
                not starts_fallback(self.main[0] in st.held_models(conn, o.item_key, used.version)):
            return None
        over = self.passed_over(conn, o.item_key, used.version)
        nxt = next_model(self.below(used.model), skip=lambda m: m[0] in over)
        return None if nxt is None else replace(used, model=nxt[0], effort=nxt[1])

    def walk(self, conn: Any, key: str, ctx: Context, run_one: Callable[[Context], Optional[str]],
             last: Callable[[], Outcome]) -> Optional[str]:
        """One paper on the one-at-a-time path: its session, then its fallback sessions while it is refused.
        `run_one(ctx)` runs and records one session and returns why the run stops after it, or None."""
        used = self.first(ctx, key)
        while True:
            stop = run_one(used)
            o = last()
            self.note(used, o)
            nxt = None if stop is not None else self.next_ctx(conn, used, o)
            if nxt is None:
                return stop
            used = nxt


def extract_api(conn: Any, queue: List[Candidate], ctx: Context, report: Any, con: Any, cfg: Any, lock: Any,
                api: Any, record: Any, supersede: Any, restore: Any, again: Set[str], requeued: Set[str],
                fb: IngestFallback) -> None:
    """The Batch API route with the fallback: the run's batch as before (without the papers sent straight on), then
    the papers its refusals held, with those, in one Message Batch per listed model, in the same run. Every batch
    goes through `api_route.extract_api`; the whole run, fallbacks included, stays within the cap by the ceilings
    already submitted (`report.api_ceiling`)."""
    direct = [c for c in queue if c.item_key in fb.redirect]
    start_on = {}
    if fb.refused_run:
        # Read again here: after a usage limit the rest of a run comes this way, some of it refused since it began.
        start_on = refused_start([c.item_key for c in direct], st.refused_models(conn, ctx.version), fb.models)
    first = [c for c in queue if c.item_key not in fb.redirect]
    start = len(report.outcomes)
    api_route.extract_api(conn, first, ctx, report, con, cfg, lock, api, record, supersede, restore, again, requeued)
    if not fb.models or report.stopped:
        return
    mine = {c.item_key for c in first}
    refused = {o.item_key for o in report.outcomes[start:] if o.item_key in mine and o.outcome == REFUSED}
    held_now = {k for k in refused if starts_fallback(fb.main[0] in st.held_models(conn, k, ctx.version))}
    items = [c for c in first if c.item_key in held_now] + direct
    if not items:
        return

    def runner(model: Model, cands: List[Candidate]) -> Round[Candidate]:
        k0 = len(report.outcomes)
        left = max(0.0, api.cap - report.api_ceiling)
        con.line(f"Refusal fallback: {len(cands)} papers go to {model[0]}:{model[1]} on the Batch API "
                 f"(${left:.2f} of the cap left)")
        api_route.extract_api(conn, cands, replace(ctx, model=model[0], effort=model[1]), report, con, cfg, lock,
                              replace(api, cap=left), record, supersede, restore, again, requeued)
        keys = {c.item_key for c in cands}
        got = {o.item_key: o for o in report.outcomes[k0:] if o.item_key in keys}
        fb.extracted.update({k: model[0] for k, o in got.items() if _done(o)})
        return Round(ok=[c for c in cands if c.item_key in got and _done(got[c.item_key])],
                     refused=[c for c in cands if c.item_key in got and got[c.item_key].outcome == REFUSED],
                     failed=[c for c in cands if c.item_key in got and not _done(got[c.item_key])
                             and got[c.item_key].outcome != REFUSED],
                     stopped=report.stopped)

    # A paper already held starts anywhere on the list; one this run's own model refused goes on below that model.
    below = {m[0] for m in fb.below(fb.main[0])}

    def skip(c: Candidate, m: Model) -> bool:
        if start_on.get(c.item_key) == m:
            return False        # its first model, which may be one it was refused on (the last, or named by hand)
        return (c.item_key in held_now and m[0] not in below) or m[0] in fb.passed_over(conn, c.item_key, ctx.version)

    run_rounds(items, fb.models, runner, fb.tally, skip=skip,
               key=lambda c: c.item_key)
