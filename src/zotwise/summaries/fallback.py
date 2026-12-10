"""Summaries' refusal fallback: refused concepts go to other models in the same run. Off unless
`summary_refusal_models` is set.

A concept is marked refused at its first refusal (no count of three), so the fallback follows the first refusal. With
a list set, the concepts of a refused batch (with `--split-refused`, only those still refused alone once the split on
the run's model is done) go to the first listed model in sessions of one concept each (so one concept's refusal does
not hold back the others), then those still refused to the next. A concept refused on a listed
model is marked refused on it, so one refused by every listed model is marked on each, plain runs skip it and
`summaries status` lists it, as before. A concept already marked on the run's model goes straight to the first listed
model it is not marked on. Each session is the run's own (`run.Batches`) on the listed model:
its rows record that model and effort in their provenance, as a `--model` run's do.

On the Batch API route each concept is already its own request: a refused one goes into one Message Batch per listed
model, in the same run, within what is left of the cap.
"""

from dataclasses import replace
from typing import Any, Dict, List, Sequence, Set, Tuple

from ..console import progress, say
from ..ingest.protected import CHANGED
from ..refusal_fallback import Model, Round, Tally, label, next_model, run_rounds
from ..sessions import STOP_ALL, STOP_STARTING, Stop, current, run_pool
from .due import Due
from .inputs import Built
from .split import FAILED as SPLIT_FAILED, OK as SPLIT_OK, REFUSED as SPLIT_REFUSED, STOP as SPLIT_STOP
from .store import Refused

__all__ = ["direct", "run_fallback"]


def _marked(marks: Sequence[Refused]) -> Dict[str, Set[str]]:
    out: Dict[str, Set[str]] = {}
    for m in marks:
        out.setdefault(m.concept_key, set()).add(m.model)
    return out


def direct(held: Sequence[Due], marks: Sequence[Refused], models: Sequence[Model]) -> Tuple[List[Due], List[Due]]:
    """(Concepts marked on the run's model that go straight to a listed model, concepts still held back)."""
    on = _marked(marks)

    def open_to(d: Due) -> bool:
        marked = on.get(d.concept.key, set())
        return next_model(models, skip=lambda m: m[0] in marked) is not None

    go = [d for d in held if open_to(d)]
    keys = {d.concept.key for d in go}
    return go, [d for d in held if d.concept.key not in keys]


def run_fallback(main: Any, items: Sequence[Built], models: Sequence[Model], marks: Sequence[Refused],
                 tally: Tally, api: Any = None, lock: Any = None) -> None:
    """The rounds after the run's own sessions or requests. `main` is the run's `run.Batches`; each round runs on a
    copy of it for the listed model. `api` set: the Batch API route (`summaries_api.run_api`), else sessions."""
    on = _marked(marks)
    run_model = main.prov.model
    rounds = {"n": 0}

    def runner(model: Model, group: List[Built]) -> Round[Built]:
        rounds["n"] += 1
        fb = main.for_model(model, f"{main.run_id}-fallback{rounds['n']}")
        say(f"fallback       {len(group)} refused concepts go to {label(model)}, one per "
            + ("request" if api is not None else "session"), main.out)
        if api is not None:
            return _api_round(fb, main, group, api, lock)
        return _session_round(fb, main, group)

    result = run_rounds(items, models, runner, tally,
                        skip=lambda b, m: m[0] == run_model or m[0] in on.get(b.due.concept.key, set()),
                        key=lambda b: b.due.concept.key)
    if result.stopped and main.totals.stopped is None:
        main.totals.stopped = result.stopped


def _sorted(fb: Any, group: Sequence[Built], stopped: Any) -> Round[Built]:
    """The round's concepts by the outcome `settle` gave each (none: not run)."""
    got: Dict[str, str] = fb.outcomes

    def pick(o: str) -> List[Built]:
        return [b for b in group if got.get(b.due.concept.key) == o]

    return Round(ok=pick(SPLIT_OK), refused=pick(SPLIT_REFUSED), failed=pick(SPLIT_FAILED), stopped=stopped)


def _session_round(fb: Any, main: Any, group: List[Built]) -> Round[Built]:
    """One session per concept on the listed model, through the worker pool; the parent stores and marks."""
    settings = current()
    fb.consecutive = main.consecutive        # the consecutive-failures stop counts across the run's sessions
    items = list(enumerate(group, 1))

    with progress(len(items), "fallback sessions") as bar:
        def work(item: Tuple[int, Built]) -> tuple:
            return fb.run_one([item[1]], str(item[0]))

        def done(item: Tuple[int, Built], result: tuple) -> Any:
            res, checked = result
            b = item[1]
            outcome = fb.settle([b], str(item[0]), f"fallback {b.due.concept.canonical}", False, res, checked)
            bar.advance()
            if outcome == SPLIT_REFUSED:
                fb.mark([b])
            if outcome == SPLIT_STOP:
                kind = STOP_ALL if (res.reason or "").startswith(CHANGED) else STOP_STARTING
                return Stop(kind, fb.totals.stopped or "stopped")
            return None

        pool = run_pool(items, work, done, settings.workers, settings.usage_check(),
                        lambda item: bar.active(f"fallback: {item[1].due.concept.canonical}"))
    main.consecutive = fb.consecutive
    if pool.usage_stopped and fb.totals.stopped is None:
        fb.totals.stopped = pool.stopped     # a usage threshold before a start: exit 3, like a usage limit
    return _sorted(fb, group, fb.totals.stopped)


def _api_round(fb: Any, main: Any, group: List[Built], api: Any, lock: Any) -> Round[Built]:
    """One Message Batch on the listed model, within what is left of the run's cap."""
    from . import api_route as summaries_api      # here: api_route imports run's helpers through the runner only
    left = max(0.0, api.cap - main.totals.api_ceiling)
    summaries_api.run_api(fb, group, [], replace(api, cap=left), lock, more=True)
    return _sorted(fb, group, fb.totals.stopped)
