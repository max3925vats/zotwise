"""Equations fill's refusal fallback: refused equations go to other models in the same run. Off unless
`equations_refusal_models` is set.

An equation is marked refused at its first refusal, so the fallback follows the first refusal. With a list set, the
equations of a refused session go to the first listed model as one session per paper (subscription) or one request
per paper (Batch API), in the same run, then those still refused to the next. A paper over one session's limits is
split as the Batch API route splits it (`api_route.pieces`). Refused on a listed model: marked refused on it, so an
equation refused by every listed model is marked on each, as before. Equations already marked on the run's model go
straight to the first listed model they are not marked on. Each session is the run's own
(`run._Sessions`) on the listed model: the stored rows record that model and effort.
"""

from dataclasses import replace
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from ..console import progress, say
from ..ingest.protected import CHANGED
from ..refusal_fallback import Model, Round, Tally, label, next_model, run_rounds
from ..sessions import STOP_ALL, STOP_STARTING, Stop, current, run_pool
from .due import Due
from .store import Refused

__all__ = ["OK", "REFUSED", "FAILED", "direct", "run_fallback"]

OK, REFUSED, FAILED = "ok", "refused", "failed"
EqKey = Tuple[str, int, str]


def _key(d: Due) -> EqKey:
    return (d.eq.item_key, d.eq.position, d.eq.extracted_at)


def _marked(marks: Sequence[Refused]) -> Dict[EqKey, Set[str]]:
    out: Dict[EqKey, Set[str]] = {}
    for m in marks:
        out.setdefault((m.item_key, m.position, m.extracted_at), set()).add(m.model)
    return out


def direct(held: Sequence[Due], marks: Sequence[Refused], models: Sequence[Model]) -> Tuple[List[Due], List[Due]]:
    """(Equations marked on the run's model that go straight to a listed model, equations still held back)."""
    on = _marked(marks)

    def open_to(d: Due) -> bool:
        marked = on.get(_key(d), set())
        return next_model(models, skip=lambda m: m[0] in marked) is not None

    go = [d for d in held if open_to(d)]
    ids = {d.eq.id for d in go}
    return go, [d for d in held if d.eq.id not in ids]


def run_fallback(main: Any, dues: Sequence[Due], models: Sequence[Model], marks: Sequence[Refused], tally: Tally,
                 api: Any = None, lock: Any = None) -> None:
    """The rounds after the run's own sessions or requests. `main` is the run's `run._Sessions`; each round runs on a
    copy of it for the listed model. `api` set: the Batch API route, else sessions."""
    from .api_route import pieces              # here: api_route is imported by run, which imports this module
    on = _marked(marks)
    run_model = main.prov.model
    groups, _ = pieces(dues)
    rounds = {"n": 0}

    def runner(model: Model, items: List[List[Due]]) -> Round[List[Due]]:
        rounds["n"] += 1
        fb = main.for_model(model, f"{main.run_id}-fallback{rounds['n']}", len(items))
        say(f"fallback       {sum(len(g) for g in items)} refused equations go to {label(model)}, one "
            + ("request" if api is not None else "session") + " per paper", main.out)
        if api is not None:
            from . import api_route as equations_api
            left = max(0.0, api.cap - main.totals.api_ceiling)
            equations_api.run_api(fb, [d for g in items for d in g], [], replace(api, cap=left), lock, more=True)
        else:
            _sessions(fb, main, items)
        return _sorted(fb, items)

    result = run_rounds(groups, models, runner, tally,
                        skip=lambda g, m: m[0] == run_model or all(m[0] in on.get(_key(d), set()) for d in g),
                        key=lambda g: tuple(d.eq.id for d in g))
    if result.stopped and main.totals.stopped is None:
        main.totals.stopped = result.stopped


def _sorted(fb: Any, items: Sequence[List[Due]]) -> Round[List[Due]]:
    """Each paper by the outcome `settle` gave its equations (none: not run). An equation whose page did not
    render gets no outcome, so the paper's is taken from any of its equations that has one."""
    got: Dict[str, str] = fb.outcomes

    def outcome(g: List[Due]) -> Optional[str]:
        return next((got[d.eq.id] for d in g if d.eq.id in got), None)

    def pick(o: str) -> List[List[Due]]:
        return [g for g in items if outcome(g) == o]

    return Round(ok=pick(OK), refused=pick(REFUSED), failed=pick(FAILED), stopped=fb.totals.stopped)


def _sessions(fb: Any, main: Any, items: List[List[Due]]) -> None:
    """One session per paper on the listed model, through the worker pool; the parent stores and marks."""
    settings = current()
    fb.consecutive = main.consecutive        # the consecutive-failures stop counts across the run's sessions
    with progress(len(items), "fallback sessions") as bar:
        def done(item: Tuple[int, List[Due]], result: Any) -> Any:
            bar.advance()
            why = fb.settle(item[0], result)
            if why is None:
                return None
            return Stop(STOP_ALL if why.startswith(CHANGED) else STOP_STARTING, why)

        pool = run_pool(list(enumerate(items, 1)), lambda item: fb.run_one(*item), done, settings.workers,
                        settings.usage_check(),
                        lambda item: bar.active(f"fallback: {item[1][0].eq.item_key}"))
    main.consecutive = fb.consecutive
    if pool.usage_stopped and fb.totals.stopped is None:
        fb.totals.stopped = pool.stopped     # a usage threshold before a start: exit 3, like a usage limit
