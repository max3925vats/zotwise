"""Split and retry a refused batch, opt-in with `summaries --split-refused`, so the concepts that were not the
cause of a refusal still get stored.

A refused batch is split in two (the first half the larger when odd, run order kept) and each half runs as its
own session on the same model. A half stored ok is kept; a refused half is split again. A refused piece of one
concept is marked refused on the model, and so is every concept of a piece still refused at the last level
(MAX_LEVELS below the original batch). Pieces run depth first, so the concepts keep their run order.

The algorithm only decides what runs next; the caller's `run_piece` runs one session and does everything else
(store, totals, the consecutive-failures count), and `mark` marks concepts refused. So a piece's session is an
ordinary session for every other rule: a usage limit, a login stop, a protected path changed, or the
consecutive-failures stop end the splitting at once (`run_piece` returns STOP), with what was stored kept and
what was not run left due and unmarked.
"""

from dataclasses import dataclass, field
from typing import Callable, Generic, List, Sequence, Tuple, TypeVar

__all__ = ["FAILED", "MAX_LEVELS", "OK", "REFUSED", "STOP", "SplitResult", "halves", "split_refused"]

T = TypeVar("T")

# Outcomes `run_piece` returns.
OK, REFUSED, FAILED, STOP = "ok", "refused", "failed", "stop"
# At most 4 levels below the original batch (15 concepts reach single concepts in 4).
MAX_LEVELS = 4


@dataclass
class SplitResult(Generic[T]):
    sessions: int = 0                                 # sessions the splitting took (the original one not counted)
    isolated: List[T] = field(default_factory=list)   # concepts marked refused, in run order
    stopped: bool = False                             # a piece's session stopped the run


def halves(items: Sequence[T]) -> Tuple[List[T], List[T]]:
    """Two halves in order, the first the larger when the count is odd."""
    k = (len(items) + 1) // 2
    return list(items[:k]), list(items[k:])


def split_refused(group: Sequence[T], run_piece: Callable[[Sequence[T], str], str],
                  mark: Callable[[Sequence[T]], None], label: str) -> SplitResult[T]:
    """Split a refused batch until only concepts refused on their own (or at the last level) are marked.

    Args:
        group: The refused batch's concepts, in run order.
        run_piece: Runs one piece as a session and returns OK, REFUSED, FAILED or STOP. The second argument is
            the piece's label, e.g. "3.1.2" for the second half of the first half of batch 3.
        mark: Marks these concepts refused on the run's model.
        label: The original batch's label.
    """
    result: SplitResult[T] = SplitResult()
    if len(group) <= 1:
        # Nothing to split: a refused batch of one concept is that concept refused on its own.
        mark(group)
        result.isolated += list(group)
        return result
    # A stack of (piece, level, label); the second half is pushed first so the first half runs first.
    first, second = halves(group)
    stack = [(second, 1, f"{label}.2"), (first, 1, f"{label}.1")]
    while stack:
        piece, level, piece_label = stack.pop()
        outcome = run_piece(piece, piece_label)
        result.sessions += 1
        if outcome == STOP:
            result.stopped = True
            return result
        if outcome != REFUSED:
            # OK is kept; FAILED leaves its concepts due and unmarked, as a failed batch does.
            continue
        if len(piece) == 1 or level >= MAX_LEVELS:
            mark(piece)
            result.isolated += list(piece)
            continue
        first, second = halves(piece)
        stack += [(second, level + 1, f"{piece_label}.2"), (first, level + 1, f"{piece_label}.1")]
    return result
