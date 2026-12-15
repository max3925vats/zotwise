"""Equations fill on the Batch API route: one Message Batch request per paper, stored as a session's would be.

`equations_route = "batch_api"` or `--route batch_api`; `equations_fallback = "batch_api"` sends what a usage limit
left. Off by default. One request per paper, not per session batch: nothing in one paper's
transcriptions depends on another's. The request's inputs keep a session's layout as a batch of one paper
(`equations.tsv`, the page images it names), so the skill text is unchanged. A paper whose pages or equations go past
one session's limits (inputs.batches) is split into the pieces a session would get, and the run says so. Each reply
goes through the session's checks and is stored by the session's own code (`run._Sessions.settle`); a refusal marks
only that paper's equations. Stored rows carry `route = batch_api`.
"""

import shutil
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, List, Sequence, Set, Tuple

from ..batch_api import ApiRun, BatchStore, Request
from ..console import alert, say
from ..skill_api import MAX_TOKENS, content_blocks, params, prompt_hash, size, system_blocks
from ..skill_batch import ROUTE, send_and_collect
from .checks import OutputUnreadable, check, parse_output
from .due import Due
from .inputs import Written, batches, write_batch
from .session import FAILED, OK, OUTPUT, SKILL_NAME
from ..session_tmp import session_tmp

KIND = "equations"
EXPECTED_OUTPUT_PER_EQUATION = 400


def open_ids(data_dir: Path) -> Set[str]:
    """Equations (`ITEMKEY#position`) in an open equations batch: skipped by every run until it is collected."""
    return {i for b in BatchStore(data_dir, KIND).blocking() for m in b.get("items", {}).values()
            for i in m.get("ids", [])}


def pieces(run: Sequence[Due]) -> Tuple[List[List[Due]], List[str]]:
    """One piece per paper, split where one paper exceeds a session's limits; and a line per split paper."""
    by_item: Dict[str, List[Due]] = {}
    for d in run:
        by_item.setdefault(d.eq.item_key, []).append(d)
    out: List[List[Due]] = []
    split: List[str] = []
    for key in sorted(by_item):
        parts = batches(by_item[key])
        if len(parts) > 1:
            split.append(f"{key}: {len(by_item[key])} equations in {len(parts)} requests (over one request's limits)")
        out += parts
    return out, split


def requests_for(runner: Any, groups: Sequence[List[Due]], tmp_root: Path) -> Tuple[List[Request], Dict[str, str]]:
    """(requests, {piece: why it cannot go as one request}). Pages that do not render are counted as a session's."""
    cfg = runner.cfg
    system = system_blocks(KIND, runner.skill_dir)
    out: List[Request] = []
    left: Dict[str, str] = {}
    seen: Dict[str, int] = {}
    for group in groups:
        key = group[0].eq.item_key
        seen[key] = seen.get(key, 0) + 1
        cid = f"{key}_{seen[key]}"
        folder = tmp_root / cid
        try:
            written = write_batch(folder, group, runner.render)
            runner.totals.page_failed += [f"{d.eq.id} (PDF p. {d.eq.page}): {why}" for d, why in written.page_failed]
            if not written.given:
                continue
            content = content_blocks(folder, f'/{SKILL_NAME} "inputs" out="{OUTPUT}"')
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        sz = size(system, content)
        why = sz.too_large()
        if why is not None:
            left[cid] = why
            continue
        out.append(Request(cid, params(cfg.equations_model, cfg.equations_effort, system, content),
                           sz.usd(cfg.equations_model, EXPECTED_OUTPUT_PER_EQUATION * len(written.given)),
                           sz.usd(cfg.equations_model, MAX_TOKENS),
                           {"ids": [d.eq.id for d in written.given], "item_key": key, "model": cfg.equations_model,
                            "effort": cfg.equations_effort, "label": f"{runner.run_id}-{cid}", "output": OUTPUT}))
    return out, left


def run_api(runner: Any, run: Sequence[Due], resumable: Sequence[Due], api: ApiRun, held: Any,
            more: bool = False) -> None:
    """Request every paper of the run, collect every ended equations batch, store through the session's code. `more`:
    a round after the run's own (a refusal fallback, or what a usage limit left), whose batches, split papers and
    over-cap items add to the totals instead of setting them."""
    cfg, totals, out = runner.cfg, runner.totals, runner.out
    totals.route = ROUTE
    runner.prov = replace(runner.prov, route=ROUTE, skill_hash=prompt_hash(KIND, runner.skill_dir))
    groups, split = pieces(run)
    for line in split:
        say(f"split          {line}", out)
    totals.split_papers = totals.split_papers + split if more else split
    tmp_root = session_tmp(cfg.data_dir) / f"equations-api-{runner.run_id}"
    try:
        requests, left = requests_for(runner, groups, tmp_root)
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)
    totals.over_cap = totals.over_cap + list(left) if more else list(left)
    rnd = send_and_collect(KIND, cfg.data_dir, requests, held, api, "paper", runner.logs, lambda m: say(m, out))
    totals.api_ceiling += rnd.submitted_usd
    totals.over_cap += list(rnd.over_cap)
    totals.batches_open = rnd.still_open
    if rnd.stopped:
        totals.stopped = rnd.stopped
        alert(f"Stopped: {rnd.stopped}", out)
        return
    by_id = {d.eq.id: d for d in [*run, *resumable]}
    totals.batches = totals.batches + len(rnd.replies) if more else len(rnd.replies)
    for i, (reply, res) in enumerate(rnd.replies, 1):
        given = [by_id[x] for x in reply.meta.get("ids", []) if x in by_id]
        if not given:
            say(f"skipped        {reply.custom_id}  no longer due; its reply is kept in the log only", out)
            continue
        totals.usd_spent += float((res.usage or {}).get("total_cost_usd") or 0)
        done = runner.done_type(Written(given=given), res)
        if res.outcome == OK:
            try:
                done.checked = check(parse_output(res.proposals or ""), [d.eq.id for d in given])
            except OutputUnreadable as exc:
                res.outcome, res.reason = FAILED, f"{exc}; nothing stored"
        runner.consecutive = 0          # every reply is stored or listed: no stop between them
        runner.count = len(rnd.replies)
        # A reply from a batch on another model (a refusal fallback's, left open) is stored and marked
        # with that model and effort.
        runner.settle(i, done, _reply_prov(runner.prov, reply.meta))
    rnd.close()
    if totals.stopped and totals.stopped.startswith("3 consecutive"):
        totals.stopped = None


def _reply_prov(prov: Any, meta: Dict[str, Any]) -> Any:
    """The run's provenance, or a copy naming the model and effort the request was sent with when they differ."""
    model, effort = meta.get("model") or prov.model, meta.get("effort") or prov.effort
    return prov if (model, effort) == (prov.model, prov.effort) else replace(prov, model=model, effort=effort)


def dry_plan(cfg: Any, run: Sequence[Due], render: Any, skill_dir: Path, usd_total: Any) -> List[str]:
    """The plan only, for --dry-run: pages rendered into a temporary folder, requests priced, nothing sent."""
    import tempfile
    from types import SimpleNamespace
    from ..batch_api import api_run, fit, with_total
    from ..skill_batch import plan_line
    groups, split = pieces(run)
    runner = SimpleNamespace(cfg=cfg, skill_dir=skill_dir, render=render, run_id="plan",
                             totals=SimpleNamespace(page_failed=[]))
    with tempfile.TemporaryDirectory(prefix="zotwise-equations-plan-") as tmp:
        requests, left = requests_for(runner, groups, Path(tmp))
    cap = with_total(api_run(cfg, usd_total), usd_total).cap
    fits, _ = fit(requests, cap)
    lines = [plan_line(requests, fits, cap, "paper"), *(f"  split {x}" for x in split)]
    if left:
        lines.append("  not sent (too large for one request): " + ", ".join(f"{k} ({w})" for k, w in left.items()))
    return lines


__all__ = ["KIND", "dry_plan", "open_ids", "pieces", "run_api"]
