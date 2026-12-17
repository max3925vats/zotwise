"""`discovery backlog triage`: one date window, in ranked batches,
with the stopping rule and the recall check. The weekly triage runner (`triage.run.triage`) does the work, one
batch at a time, with the batch's candidates as its rows; there is no second runner.

Per invocation: the route is explicit (`subscription` or `batch_api`); a subscription usage limit stops the run
(exit 3) unless `--fallback batch_api`, which sends the rest to the Batch API within the cap. One `Spend` of
`--usd-cap` (default `api_usd_cap_per_run`) is shared by every Batch API batch of the invocation; when a batch does
not fit what is left, the run stops there with one line and the queue waits (the queue is the store). A batch begun
and not finished (a stop or a crash) is finished first on the next run.

Queue: the window's candidates (windows.queue), highest score first under the cold version the window was ranked
under (windows.ranked_version); the bar is not applied. Every batch records that version, so the notes find each
member's score. A member with no score under it is not queued: it waits for `backlog rank` or `backfill rank`, the
result line counts it (`waiting_rerank`), and the window is not done while any wait. A member a rank under that
version tried and could not score is not waited for: it is never triaged and the result line counts it
(`could_not_score`). After each ranked
batch the rule (stop.py) reads the window's last two ranked batches pooled; when it fires, the stop point is the
last ranked candidate, kept as the share of the window's ranking (members in play) at or above it, and a uniform
sample of 300 below it is triaged as check batches. Recall at
0.90 or more ends the window, unless a member waits for a re-rank (Runner._evaluate); under it ranked batches resume
and the rule and check repeat with a new sample.

`discovery backfill triage` is this runner over a backfill window; only its window's
membership, its messages and its result line's prefix differ.
"""

import dataclasses
import json
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ...ingest.extract import Extractor, run_claude
from ..triage.apirun import CONFIG_CAP, Spend
from ..triage.batch import BatchRoute
from ..triage.context import Context
from ..triage.prices import CACHE_WRITE_MULTIPLIER_1H, PRICES, UnknownModel, cost
from ..triage.run import BATCH_API, EXIT_LIMIT, EXIT_OK, EXIT_STOP, Totals, TriageOptions, triage
from ..store import NOT_SLIMMED
from ..triage.store import FAILS_TO_GIVE_UP
from . import stop
from .windows import (BACKFILL, CHECK, CHECKING, DONE, OPEN, RANKED, STOPPED, Batch, Window, add_spend, finish_batch,
                      members_above_share, new_batch, open_batch, queue, ranked_history, save_window, set_state, state,
                      still_to_triage, stop_share, could_not_score, unscored_split, verdict_counts, waiting_rerank)

RESULT_PREFIX = "backlog-triage-result: "
BACKFILL_RESULT_PREFIX = "backfill-triage-result: "      # the same fields
DEFAULT_BATCH = 200
SESSION_BATCH = 25          # candidates per subscription session inside a ranked batch, as weekly


@dataclass(frozen=True)
class BacklogOptions:
    route: str
    batch: int = DEFAULT_BATCH
    limit: Optional[int] = None
    usd_cap: float = 25.0
    fallback: bool = False
    cap_name: str = CONFIG_CAP        # where usd_cap came from, for the lines that name it


@dataclass
class Outcome:
    window: Window
    route: str
    triaged: int = 0
    usd: float = 0.0
    exit_reason: str = "done"
    code: int = EXIT_OK
    queue_left: int = 0
    waiting_rerank: int = 0          # members with no score under the window's version, left for a re-rank
    could_not_score: int = 0         # members a rank under that version tried and could not score; never triaged
    batches: List[str] = field(default_factory=list)

    def result_line(self) -> str:
        data = {"window_id": self.window.window_id, "route": self.route, "triaged": self.triaged,
                "usd_spent": round(self.usd, 4), "queue_left": self.queue_left, "window_status": self.window.status,
                "exit_reason": self.exit_reason, "waiting_rerank": self.waiting_rerank,
                "could_not_score": self.could_not_score}
        prefix = BACKFILL_RESULT_PREFIX if self.window.source == BACKFILL else RESULT_PREFIX
        return prefix + json.dumps(data, sort_keys=True)


def _usd(t: Totals) -> float:
    """What the run's Batch API requests cost, each model's share at its own price: a request a refusal model
    answered is priced at that model, not at triage_model. A model with no price (a batch submitted under an older
    prices table) is priced at the dearest known model: an upper bound, so the spend caps never count it free."""
    total = 0.0
    for (route, model, _), stats in t.cache.items():
        if route != BATCH_API:
            continue
        use = stats.usage.as_dict()
        try:
            total += cost(model, use, write_multiplier=CACHE_WRITE_MULTIPLIER_1H)
        except UnknownModel:
            total += max(cost(m, use, write_multiplier=CACHE_WRITE_MULTIPLIER_1H) for m in PRICES)
    return total


def _rows_for(conn: sqlite3.Connection, ids: Sequence[int], version: str, phash: str) -> List[sqlite3.Row]:
    """The candidates among `ids` still to triage (no triage row, not failed twice), with their scores."""
    if not ids:
        return []
    rows = conn.execute(
        f"SELECT c.*, s.score, s.above_bar FROM candidates c LEFT JOIN scores s ON s.cand_id = c.cand_id "
        f"AND s.model_version = ? WHERE c.cand_id IN ({','.join('?' * len(ids))}) AND {NOT_SLIMMED} "
        "AND NOT EXISTS (SELECT 1 FROM triage t WHERE t.cand_id = c.cand_id) "
        "AND NOT EXISTS (SELECT 1 FROM triage_failures f WHERE f.cand_id = c.cand_id AND f.prompt_hash = ? "
        "AND f.fails >= ?) AND NOT EXISTS (SELECT 1 FROM backlog_members m WHERE m.cand_id = c.cand_id) "
        "ORDER BY s.score DESC, c.cand_id", (version, *ids, phash, FAILS_TO_GIVE_UP)).fetchall()
    return list(rows)


class Runner:
    """One invocation over one window (module docstring)."""

    def __init__(self, ctx: Context, cfg: Config, w: Window, opts: BacklogOptions, run_id: str,
                 out: Optional[TextIO], extractor: Extractor = run_claude, client_factory: Optional[Any] = None,
                 route_factory: Callable[[Any], BatchRoute] = BatchRoute,
                 now: Callable[[], datetime] = lambda: datetime.now(timezone.utc)) -> None:
        self.ctx, self.conn, self.w, self.opts = ctx, ctx.conn, w, opts
        # The route's own fallback rule for this invocation, and its cap.
        self.cfg = dataclasses.replace(cfg, triage_fallback=BATCH_API if opts.fallback else "none",
                                       api_usd_cap_per_run=opts.usd_cap)
        self.run_id, self.out = run_id, out
        self.extractor, self.client_factory, self.route_factory, self.now = extractor, client_factory, route_factory, now
        self.spend = Spend(opts.usd_cap, name=opts.cap_name)
        self.version, self.phash = ctx.bar.model_version, ctx.phash
        self.o = Outcome(w, opts.route)
        self._halt = False               # members wait for a re-rank and nothing else can go on: end this run

    # The queue below the current point, for counts and the check sample.
    def _queue(self) -> List[sqlite3.Row]:
        return queue(self.conn, self.w, self.version, self.phash, self.ctx.skip)

    def run(self) -> Outcome:
        while self._step():
            pass
        unfinished = open_batch(self.conn, self.w)
        self.o.waiting_rerank, self.o.could_not_score = unscored_split(self.conn, self.w, self.version,
                                                                       self.ctx.skip)
        self.o.queue_left = len(self._queue()) + (
            len(still_to_triage(self.conn, unfinished.batch_no, self.version, self.phash)) if unfinished else 0)
        return self.o

    def _left(self) -> Optional[int]:
        return None if self.opts.limit is None else self.opts.limit - self.o.triaged

    def _step(self) -> bool:
        """One batch (or one state change). False when the invocation ends; `self.o` says why."""
        if self._halt:
            return False
        if self.w.status == DONE:
            self.o.exit_reason = "done"
            return False
        left = self._left()
        if left is not None and left <= 0:
            self.o.exit_reason = "limit"
            return False
        b = open_batch(self.conn, self.w)
        if b is None:
            b = self._next_batch(left)
            if b is None:
                if self._halt:
                    return False
                return self.w.status != DONE or self._done()
        return self._run_batch(b)

    def _done(self) -> bool:
        self.o.exit_reason = "done"
        return False

    def _size(self, left: Optional[int]) -> int:
        return self.opts.batch if left is None else max(1, min(self.opts.batch, left))

    def _next_batch(self, left: Optional[int]) -> Optional[Batch]:
        """The next ranked or check batch; None after a state change (window done, check evaluated)."""
        stamp = self.now()
        if self.w.status == OPEN:
            q = self._queue()
            if not q and (waiting := waiting_rerank(self.conn, self.w, self.version, self.ctx.skip)):
                # Not done: those members are in the window but scored only under another version.
                self.o.exit_reason, self._halt = "waiting_rerank", True
                say(f"{self.w.command} triage: window {self.w.label} has nothing left scored under {self.version}; "
                    f"{waiting} waiting for a re-rank (`zotwise discovery {self.w.command} rank`)", self.out)
                return None
            if not q:
                self.w.status = DONE
                save_window(self.conn, self.w)
                unscored = could_not_score(self.conn, self.w, self.version, self.ctx.skip)
                say(f"{self.w.command} triage: window {self.w.label} has no candidate left to triage; done"
                    + (f" ({unscored} could not be scored)" if unscored else ""), self.out)
                return None
            return new_batch(self.conn, self.w, RANKED, q[:self._size(left)], self.run_id, self.phash, self.version,
                             self.opts.route, stamp)
        check = state(self.conn, self._check_key()) or {}
        rows = _rows_for(self.conn, check.get("ids", []), self.version, self.phash)
        if rows:
            self.w.status = CHECKING
            save_window(self.conn, self.w)
            return new_batch(self.conn, self.w, CHECK, rows[:self._size(left)], self.run_id, self.phash, self.version,
                             self.opts.route, stamp)
        self._evaluate(check)
        return None

    def _check_key(self) -> str:
        return f"check:{self.w.window_id}:{len(self.w.recall) + 1}"

    def _evaluate(self, check: dict) -> None:
        """Every sampled candidate is judged (or failed): estimate recall, end the window or resume ranking.

        A window is never done while a member waits for a re-rank: such a member has no score under the window's
        version, so it was neither ranked nor sampled and may belong above the stop point. A check that would end
        the window then holds it (marked on the check, its estimate not yet recorded) and ends the run with
        `waiting_rerank`; each later run reads the same check again, spending nothing, until the rank has scored
        them. Once nothing waits, a held check resumes ranked triage when the rank put any member still to triage
        above the stop point, so those are judged before the window ends; otherwise the window is done."""
        close, adjacent, not_, _ = verdict_counts(self.conn, check.get("ids", []), self.phash)
        found = sum(h for h, _ in ranked_history(self.conn, self.w))
        est = stop.recall(found, close + adjacent, close + adjacent + not_, int(check.get("below", 0)))
        value = 1.0 if est is None else est
        head = (f"Recall check {len(self.w.recall) + 1}: found above {found}, sample {close + adjacent} of "
                f"{close + adjacent + not_} relevant, below the stop point {check.get('below', 0)}: estimated recall "
                f"{value:.3f}; ")
        passed = value >= stop.RECALL_TARGET
        if passed and (waiting := waiting_rerank(self.conn, self.w, self.version, self.ctx.skip)):
            if not check.get("held"):
                set_state(self.conn, self._check_key(), {**check, "held": True})
            self.o.exit_reason, self._halt = "waiting_rerank", True
            say(head + f"window not done: {waiting} waiting for a re-rank "
                f"(`zotwise discovery {self.w.command} rank`)", self.out)
            return
        above = self._above_stop_point(check) if passed and check.get("held") else 0
        self.w.recall.append(round(value, 4))
        self.w.status = DONE if passed and not above else OPEN
        save_window(self.conn, self.w)
        if self.w.status == DONE:
            tail = "window done"
        elif above:
            tail = f"ranked triage resumes: the re-rank put {above} still to triage above the stop point"
        else:
            tail = "ranked triage resumes"
        say(head + tail, self.out)

    def _above_stop_point(self, check: dict) -> int:
        """How many members still to triage rank above the window's stop point under its version now. The stop
        point is a share of the window's ranking (stop_share), so a re-rank under a cold version on another scale
        compares places, not scores. A check recorded before the share was kept gets it here, once, from the stop
        point's own batch, and stores it."""
        share = check.get("share")
        if share is None:
            share = stop_share(self.conn, self.w, self.ctx.skip)
            if share is None:
                return 0
            set_state(self.conn, self._check_key(), {**check, "share": share})
        top = members_above_share(self.conn, self.w, self.version, self.ctx.skip, float(share))
        return sum(1 for r in self._queue() if int(r["cand_id"]) in top)

    def _triage(self, rows: Sequence[Any]) -> Totals:
        return triage(self.ctx, self.cfg, self.run_id, TriageOptions(self.opts.route, SESSION_BATCH, None, head_as_item=True), self.out,
                      self.extractor, self.client_factory, self.route_factory, rows=rows, spend=self.spend)

    def _run_batch(self, b: Batch) -> bool:
        """Triages what is left of the batch (twice at most, for members that failed once), then finishes it."""
        usd = 0.0
        for _ in range(2):
            rows = still_to_triage(self.conn, b.batch_no, self.version, self.phash)
            if not rows:
                break
            t = self._triage(rows)
            spent = _usd(t)
            usd += spent
            self.o.usd += spent
            self.o.triaged += sum(t.by_route.values())
            if not self._clean(t, b, usd):
                return False
        self._finish(b, usd)
        return True

    def _clean(self, t: Totals, b: Batch, usd: float) -> bool:
        """False (with the reason set) when the batch could not be finished this run."""
        if t.code == EXIT_OK and not t.stopped and not t.left_out:
            return True
        add_spend(self.conn, b.batch_no, usd)
        if t.code == EXIT_LIMIT:
            self.o.exit_reason, self.o.code = "usage_limit", EXIT_LIMIT
        elif t.left_out and t.code == EXIT_OK and not t.stopped:
            left = len(self._queue()) + len(still_to_triage(self.conn, b.batch_no, self.version, self.phash))
            alert(f"{self.w.command} triage: the ${self.opts.usd_cap:.2f} cap is reached, {left} left in this window; run again",
                  self.out)
            self.o.exit_reason = "cap"
        else:
            self.o.exit_reason, self.o.code = "error", t.code or EXIT_STOP
            if t.stopped:
                alert(f"{self.w.command} triage stopped: {t.stopped}", self.out)
        return False

    def _finish(self, b: Batch, usd: float) -> None:
        share = upper = None
        if b.kind == RANKED:
            ids = [int(r[0]) for r in self.conn.execute("SELECT cand_id FROM backlog_members WHERE batch_no = ?",
                                                        (b.batch_no,))]
            c, a, n, _ = verdict_counts(self.conn, ids, self.phash)
            history = ranked_history(self.conn, self.w) + [(c + a, c + a + n)]
            _, _, share, upper = stop.pooled(history)
        counts = finish_batch(self.conn, b, self.phash, usd, self.now(), share, upper)
        row = self.conn.execute("SELECT score_hi, score_lo FROM backlog_batches WHERE batch_no = ?",
                                (b.batch_no,)).fetchone()
        self.o.batches.append(batch_line(b, counts, row["score_hi"], row["score_lo"], share, upper, usd))
        say(self.o.batches[-1], self.out)
        if b.kind == RANKED and stop.rule_fires(ranked_history(self.conn, self.w)):
            self._stop_here(row["score_lo"])
        elif b.kind == CHECK:
            check = state(self.conn, self._check_key()) or {}
            if not _rows_for(self.conn, check.get("ids", []), self.version, self.phash):
                self._evaluate(check)       # the sample is complete: no --limit may end the run before this

    def _stop_here(self, score_lo: Optional[float]) -> None:
        """The rule fired: record the stop point and draw the check sample from the queue below it."""
        q = self._queue()
        k = len(self.w.recall) + 1
        seed = self.w.window_id * 1000 + k
        sample = stop.draw_sample([int(r["cand_id"]) for r in q], seed)
        set_state(self.conn, self._check_key(), {"ids": sample, "below": len(q), "seed": seed,
                                                 "share": stop_share(self.conn, self.w, self.ctx.skip)})
        self.w.stop_score, self.w.check_seed, self.w.status = score_lo, seed, STOPPED
        save_window(self.conn, self.w)
        say(f"Stopping rule: upper bound below {stop.STOP_BELOW:.0%} over the last {stop.POOLED} ranked batches; stop "
            f"point score {score_lo if score_lo is not None else '-'}; check sample {len(sample)} of {len(q)} below it "
            f"(seed {seed})", self.out)


def batch_line(b: Batch, counts: Tuple[int, int, int, int], hi: Optional[float], lo: Optional[float],
               share: Optional[float], upper: Optional[float], usd: float) -> str:
    close, adjacent, not_, failed = counts
    scores = f"scores {hi:.3f} to {lo:.3f}" if hi is not None and lo is not None else "scores -"
    rule = f"; pooled share {share:.3f}, upper {upper:.4f}" if share is not None and upper is not None else ""
    return (f"batch {b.batch_no} ({b.kind}, {b.size}): {scores}; read {close}"
            + (f", adjacent {adjacent}" if adjacent else "") + f", not {not_}, "
            f"not judged {failed}{rule}; route {b.route}, ${usd:.2f}")


__all__ = ["BACKFILL_RESULT_PREFIX", "DEFAULT_BATCH", "RESULT_PREFIX", "BacklogOptions", "Outcome", "Runner", "batch_line"]
