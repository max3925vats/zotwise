"""A process pool for `check` and `check calibrate`.

`check_workers` processes (default 0: the core count minus 1, at least 1; 1 is the serial path, unchanged). A worker
reads one PDF and scores that paper's rows and returns them; the parent writes `checks.sqlite` in queue order, so the
results do not depend on the worker count. A Python error in a worker fails only that paper, with its reason. A hard
crash (the pool breaks) is told apart by running what was left one paper per fresh process, so only the paper that
crashes fails. Embeddings stay as they are (one text per call, on purpose); network steps stay at their limits.
"""

import logging
import os
from concurrent.futures import Future, ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, TypeVar

from ..console import LOG_ONLY_LIBRARIES

T = TypeVar("T")

OK, NOT_CHECKED, CRASHED = "ok", "not_checked", "crashed"


def worker_count(configured: int) -> int:
    """`check_workers`: 0 is the core count minus 1, at least 1."""
    if configured >= 1:
        return configured
    return max(1, (os.cpu_count() or 2) - 1)


def check_task(item: Dict[str, Any], record: Dict[str, Any], expected: Optional[str], t: Any) -> Tuple[str, Any]:
    """One paper, in a worker: (OK, (rows, attachment outcome, attachment score, sha256_read)) or (NOT_CHECKED, why).
    The same steps and order as the serial `run._check_one` before it writes."""
    from .pages import PdfUnavailable, item_text
    from .rows import check_paper
    try:
        pdf = item_text(item)
    except PdfUnavailable as exc:
        return NOT_CHECKED, str(exc)
    if expected is not None and pdf.sha256_read != expected:
        return NOT_CHECKED, "PDF differs from the one extracted from"
    result = check_paper(item, record, pdf, t)
    a = result.attachment
    rows = [(r.field, r.position, r.outcome, r.score, r.pages) for r in result.rows]
    return OK, (rows, a.outcome if a else None, a.score if a else None, pdf.sha256_read)


def _quiet_pdf_readers() -> None:
    """In each worker process: the PDF readers' notices about malformed files go nowhere. A worker does not
    inherit the parent's log handlers, so without this Python's last-resort handler prints them to the terminal,
    once per paper; the text they recover is scored as usual."""
    for name in LOG_ONLY_LIBRARIES:
        lg = logging.getLogger(name)
        lg.addHandler(logging.NullHandler())
        lg.propagate = False


def _guarded(fn: Callable[..., Tuple[str, Any]], *args: Any) -> Tuple[str, Any]:
    try:
        return fn(*args)
    except Exception as exc:  # noqa: BLE001  (a paper's own failure, reported for that paper only)
        return CRASHED, f"{type(exc).__name__}: {exc}"


def ordered(tasks: Sequence[Tuple[Any, ...]], fn: Callable[..., Tuple[str, Any]], workers: int,
            done: Callable[[int, Tuple[str, Any]], None]) -> None:
    """Run `fn(*task)` for every task on `workers` processes; `done(i, result)` in the parent, in task order."""
    results: Dict[int, Tuple[str, Any]] = {}
    nxt = 0

    def flush() -> None:
        nonlocal nxt
        while nxt in results:
            done(nxt, results.pop(nxt))
            nxt += 1

    left = list(range(len(tasks)))
    with ProcessPoolExecutor(max_workers=workers, initializer=_quiet_pdf_readers) as pool:
        futures: List[Tuple[int, "Future[Tuple[str, Any]]"]] = [(i, pool.submit(_guarded, fn, *tasks[i])) for i in left]
        broken: List[int] = []
        for i, fut in futures:
            try:
                results[i] = fut.result()
            except BrokenProcessPool:
                broken.append(i)
                continue
            flush()
    for i in broken:
        # One paper per fresh process: only the one that crashes the process fails.
        with ProcessPoolExecutor(max_workers=1, initializer=_quiet_pdf_readers) as alone:
            try:
                results[i] = alone.submit(_guarded, fn, *tasks[i]).result()
            except BrokenProcessPool:
                results[i] = (CRASHED, "the check process crashed on this paper")
        flush()
    flush()


def prefetch(keys: Sequence[str], read: Callable[[str], Tuple[str, Any]], workers: int) -> Dict[str, Tuple[str, Any]]:
    """`read(key)` for every key on `workers` processes: key -> (OK, value) or (NOT_CHECKED / CRASHED, why)."""
    out: Dict[str, Tuple[str, Any]] = {}
    ordered([(k,) for k in keys], read, workers, lambda i, r: out.__setitem__(keys[i], r))
    return out


__all__ = ["CRASHED", "NOT_CHECKED", "OK", "check_task", "ordered", "prefetch", "worker_count"]
