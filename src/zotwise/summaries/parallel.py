"""Summaries with several sessions at once, or with the usage check before each start.

Batches run on worker threads; the parent stores each as it finishes (`Batches.settle`). With `--split-refused` a
refused batch's halves join the same queue as new items, and so do their halves, as split.py decides one at a time:
a refused piece of one concept, or one at the last level, is marked refused. The split line of a batch prints when its
last piece ends; its isolated concepts keep their run order. A usage limit, a login stop or three consecutive
failures start nothing new and let running sessions finish; a protected path changed stops the running sessions too.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

from ..console import progress, say
from ..ingest.protected import CHANGED
from ..sessions import STOP_ALL, STOP_STARTING, Settings, Stop, run_pool
from .inputs import Built
from .split import MAX_LEVELS, REFUSED as SPLIT_REFUSED, STOP as SPLIT_STOP, halves


@dataclass(frozen=True)
class Piece:
    """A batch (level 0) or a piece of a split one."""

    group: Sequence[Built]
    label: str
    batch: int
    level: int = 0


@dataclass
class _Split:
    concepts: int
    order: Dict[str, int]
    sessions: int = 0
    pending: int = 0
    isolated: List[Built] = field(default_factory=list)


def run_parallel(runner: Any, groups: Sequence[Sequence[Built]], split: bool, settings: Settings) -> None:
    """`runner` is summaries.run.Batches. The queue grows as refused batches split."""
    totals, out = runner.totals, runner.out
    queue: List[Piece] = [Piece(g, str(i), i) for i, g in enumerate(groups, 1)]
    splits: Dict[int, _Split] = {}
    stopped: Dict[str, bool] = {"any": False}

    def where(p: Piece) -> str:
        return f"batch {p.label}/{len(groups)}" if p.level == 0 else f"batch {p.label}"

    def push_halves(p: Piece, s: _Split) -> None:
        first, second = halves(p.group)
        for k, half in ((1, first), (2, second)):
            queue.append(Piece(half, f"{p.label}.{k}", p.batch, p.level + 1))
            s.pending += 1

    def isolate(p: Piece, s: _Split) -> None:
        runner.mark(p.group)
        s.isolated += list(p.group)

    def close(batch: int) -> None:
        s = splits[batch]
        isolated = [b.due.concept.canonical for b in sorted(s.isolated, key=lambda b: s.order[b.due.concept.key])]
        totals.split.append({"batch": batch, "concepts": s.concepts, "sessions": s.sessions, "isolated": isolated,
                             "stopped": stopped["any"]})
        say(f"split          batch {batch}/{len(groups)}  {s.concepts} concepts: {s.sessions} sessions, "
            f"{len(isolated)} isolated" + (", stopped before the end" if stopped["any"] else ""), out)

    with progress(len(groups), "batches") as bar:
        def start(p: Piece) -> None:
            bar.active(f"batch {p.label}: {', '.join(b.due.concept.canonical for b in p.group[:3])}"
                       + (" ..." if len(p.group) > 3 else ""))

        def work(p: Piece) -> tuple:
            return runner.run_one(p.group, p.label)

        def done(p: Piece, result: tuple) -> Optional[Stop]:
            res, checked = result
            outcome = runner.settle(p.group, p.label, where(p), p.level == 0, res, checked)
            if p.level == 0:
                bar.advance()
            s = splits.get(p.batch)
            if s is not None and p.level > 0:
                s.sessions += 1
                s.pending -= 1
            if outcome == SPLIT_STOP:
                stopped["any"] = True
                kind = STOP_ALL if (res.reason or "").startswith(CHANGED) else STOP_STARTING
                return Stop(kind, totals.stopped or "stopped")
            if outcome == SPLIT_REFUSED and p.level == 0:
                totals.refused.append(f"batch {p.batch}: {res.reason}")
                if not split:
                    runner.mark(p.group)          # every concept of the batch
                    return None
                s = splits[p.batch] = _Split(len(p.group), {b.due.concept.key: i for i, b in enumerate(p.group)})
                if len(p.group) <= 1:
                    isolate(p, s)
                else:
                    push_halves(p, s)
            elif outcome == SPLIT_REFUSED and s is not None:
                if len(p.group) == 1 or p.level >= MAX_LEVELS:
                    isolate(p, s)
                else:
                    push_halves(p, s)
            if s is not None and s.pending == 0:
                close(p.batch)
                splits.pop(p.batch)
            return None

        result = run_pool(queue, work, done, settings.workers, settings.usage_check(), start)
    if result.usage_stopped and totals.stopped is None:
        # A usage threshold before a start ends the run like a usage limit (exit 3); what ran is stored.
        totals.stopped = result.stopped
        stopped["any"] = True
    for batch in list(splits):
        close(batch)            # a split cut short by a stop: its line still prints


__all__ = ["Piece", "run_parallel"]
