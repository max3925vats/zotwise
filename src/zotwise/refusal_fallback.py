"""The refusal fallback rounds, shared by ingest, summaries, equations fill and consolidate.

Off by default: each step has a list in config.toml (`extract_refusal_models`, `summary_refusal_models`,
`equations_refusal_models`, `consolidate_refusal_models`), empty unless it is filled in, and `--no-fallback` empties it
for one run. Items the step's own model refused go down the list in order: one round per listed model, each round
holding only the items still refused, so an item stored on one model never goes to the next. A model the item is
already held or marked refused on is passed over for that item (`skip`).

This module only decides what runs next and keeps the counts. Each step passes its own runner, as summaries'
`split.py` does with `run_piece`: the runner runs one round on one model and does everything else (the session or
request, its checks, the store, the marks and the holds on that model). So a fallback session is an ordinary session
for every other rule: a usage limit, a login stop, a protected path changed, the consecutive-failures stop or the cost
cap end the rounds at once (the runner says `stopped`), with what was stored kept and the rest left as the step's own
code leaves it. Modelled on discovery triage's `RefusalTally` and per-model rounds (`discovery/triage/refusals.py`).
"""

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Generic, List, Optional, Sequence, Tuple, TypeVar

__all__ = ["Model", "Round", "Rounds", "Tally", "header_line", "label", "models_for", "next_model", "run_rounds"]

T = TypeVar("T")
Model = Tuple[str, str]      # (model, effort)
OFF = "refusal fallback: off"


def label(model: Model) -> str:
    return f"{model[0]}:{model[1]}"


def models_for(configured: Sequence[Model], no_fallback: bool = False) -> Tuple[Model, ...]:
    """The list a run uses: the step's config list, or none under `--no-fallback`."""
    return () if no_fallback else tuple(configured)


def header_line(models: Sequence[Model]) -> str:
    """What a run's header and its dry run print: the list in use, or `refusal fallback: off`."""
    return f"refusal fallback: {', '.join(label(m) for m in models)}" if models else OFF


def next_model(models: Sequence[Model], after: Optional[Model] = None,
               skip: Callable[[Model], bool] = lambda m: False) -> Optional[Model]:
    """The first listed model after `after` (from the start when None, or when `after` is not listed) that `skip`
    does not pass over, or None when the list has none left."""
    order = list(models)
    start = order.index(after) + 1 if after is not None and after in order else 0
    return next((m for m in order[start:] if not skip(m)), None)


@dataclass
class Tally:
    """Per fallback model: items sent, items stored ok, items refused there. In list order of first use."""

    sent: Dict[str, int] = field(default_factory=dict)
    ok: Dict[str, int] = field(default_factory=dict)
    refused: Dict[str, int] = field(default_factory=dict)

    def went(self, model: Model, n: int = 1) -> None:
        self._add(self.sent, model, n)

    def stored(self, model: Model, n: int = 1) -> None:
        self._add(self.ok, model, n)

    def refused_on(self, model: Model, n: int = 1) -> None:
        self._add(self.refused, model, n)

    @staticmethod
    def _add(counts: Dict[str, int], model: Model, n: int) -> None:
        counts[label(model)] = counts.get(label(model), 0) + n

    def __bool__(self) -> bool:
        return bool(self.sent)

    def lines(self, stored_word: str = "stored") -> List[str]:
        """One line per model sent to, e.g. `Refusal fallback: sent 3 to claude-opus-5:high, 2 extracted, 1 still
        refused`. None when nothing went."""
        return [f"Refusal fallback: sent {n} to {m}, {self.ok.get(m, 0)} {stored_word}, "
                f"{self.refused.get(m, 0)} still refused" for m, n in self.sent.items()]

    def as_log(self) -> List[Dict[str, Any]]:
        """For the run log line (the weekly note sums these): one entry per model sent to."""
        return [{"model": m, "sent": n, "ok": self.ok.get(m, 0), "refused": self.refused.get(m, 0)}
                for m, n in self.sent.items()]

    def merge(self, other: "Tally") -> None:
        for mine, theirs in ((self.sent, other.sent), (self.ok, other.ok), (self.refused, other.refused)):
            for k, v in theirs.items():
                mine[k] = mine.get(k, 0) + v


@dataclass
class Round(Generic[T]):
    """What a runner did with one round on one model. Items in none of the lists were not run (a stop, the cost
    cap, a batch still open): they are left as the step's own code leaves them."""

    ok: List[T] = field(default_factory=list)
    refused: List[T] = field(default_factory=list)
    failed: List[T] = field(default_factory=list)
    stopped: Optional[str] = None


@dataclass
class Rounds(Generic[T]):
    """What all the rounds did: the items refused by every model they went to, and why the rounds stopped early."""

    still: List[T] = field(default_factory=list)
    stopped: Optional[str] = None


def run_rounds(items: Sequence[T], models: Sequence[Model], runner: Callable[[Model, List[T]], Round[T]],
               tally: Tally, skip: Callable[[T, Model], bool] = lambda item, m: False,
               key: Callable[[T], Any] = lambda item: item) -> Rounds[T]:
    """Run the refused `items` down `models`, one round per model in order.

    Args:
        items: The items refused on the step's own model (and the held or marked ones sent straight on), in run order.
        models: The step's list in use.
        runner: Runs one round: (model, items) -> Round. It stores, marks and counts on that model itself.
        tally: Counts sent, ok and refused per model.
        skip: True when an item is already held or marked refused on a model: it is not sent there, and goes on.
        key: An item's identity, for telling the runner's lists apart (items may be unhashable).
    """
    pending = list(items)
    result: Rounds[T] = Rounds()
    for model in models:
        if not pending:
            break
        go = [i for i in pending if not skip(i, model)]
        if not go:
            continue
        tally.went(model, len(go))
        rnd = runner(model, go)
        tally.stored(model, len(rnd.ok))
        tally.refused_on(model, len(rnd.refused))
        refused = {key(i) for i in rnd.refused}
        sent = {key(i) for i in go}
        # Items refused here go on; items stored, failed or not run leave the rounds. Items not sent stay pending.
        pending = [i for i in pending if key(i) not in sent or key(i) in refused]
        if rnd.stopped is not None:
            result.stopped = rnd.stopped
            return result
    result.still = pending
    return result
