"""Ingest's Batch API route: `extract_route = "batch_api"` or `--route
batch_api`, and the `extract_fallback = "batch_api"` after a usage limit. Off by default.

One request per paper, no tools, through the shared runner (`batch_api.py`), built and checked with the experiment
API arm's own code (`experiment/api_request.py`, `api_reply.py`), never a copy: `pdf` sends the repaired PDF, `md`
the Markdown, `mixed` the Markdown plus a PDF of the pages the caption rule chooses. Each item is prepared exactly as
for a session (`extract._prepare`, the attachment gate, `input_items.prepare`), so the
fallbacks to `pdf` (no Markdown, or a `mixed` item over 60% of its pages or with an unreadable text layer)
apply per item. The model and effort are the run's (config's `model` and `effort`, or --model and --effort).

Each reply goes through the session's checks (parse, item key, schema, hash) and `settle`, which never overwrites. A
`refusal` stop reason is refused on that model, with a session refusal's holds. The page coverage rule does not apply
(no Read tool): the record says so in `source.page_coverage`, and gains `source.route = "batch_api"`. Records from the
subscription route are as before.

Cost: every request is priced before anything is sent (no network) and the run keeps within `api_usd_cap_per_run`, or
`--usd-total` when lower, by the ceiling; papers that do not fit wait for the next run. Locks: the library lock is held
to queue and to record the batch in `data/ingest_batches.jsonl`, released while polling (every `api_batch_poll_minutes` for up to
`api_batch_max_wait_hours`), and taken again, waiting, to write the records; the run's usual finish (references,
database, render) follows under it. A batch still open is collected by the next run, and its papers are skipped by
every run meanwhile, on both routes (`in a submitted batch`).
"""

import io
import json
import logging
import shutil
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set

from pypdf import PdfReader

from ..batch_api import ApiRun, BatchStore, Reply, Request, api_run, collect, fit, minutes, wait_all, with_total
from ..batch_intent import UNRECONCILED
from ..checks.pages import PdfUnavailable, pdf_bytes
from ..config import Config
from ..console import Console, examples, item
from ..discovery.triage.apikey import KeyFailure
from ..discovery.triage.batch import ApiUnavailable
from ..experiment.api_reply import classify_reply
from ..experiment.api_request import MAX_PAGES, MAX_REQUEST_BYTES, Paper, api_arm, estimate, params, request_bytes, \
    system_blocks
from ..lock import LOCK_WAIT_SECONDS, Held
from . import summary
from .extract import FAILED, GATE_HOLDS, MODEL_MISMATCH, OK, SKIPPED, WRONG_PDF, Context, Outcome, _keep_previous_log, _prepare, utc_iso
from .input_items import prepare, schema_for
from .input_modes import MD, MIXED, PDF
from .protected import writing
from .queue import Candidate
from .report import RunReport
from .skill import SKILL_DIR
from ..session_tmp import session_tmp

logger = logging.getLogger(__name__)

KIND = "ingest"
ROUTE = "batch_api"
IN_BATCH = "in a submitted batch"
NO_COVERAGE = "not checked: the Batch API route has no Read tool"
# A dry run that cannot count a PDF's pages prices it from its size at this many bytes a page. Papers in the
# library take about 7 KB a page at the least (110 KB is typical), so the guess stays above the real count.
BYTES_PER_PAGE_FLOOR = 4000


def open_keys(data_dir: Path) -> Set[str]:
    """Papers in an open ingest batch: skipped by every run until it is collected."""
    return BatchStore(data_dir, KIND).pending_ids()


@dataclass
class Built:
    """The requests of a queue, and the papers that will not be sent (with their outcomes, recorded as a session's)."""

    requests: List[Request] = field(default_factory=list)
    outcomes: List[Outcome] = field(default_factory=list)
    left: Dict[str, str] = field(default_factory=dict)       # key -> why it cannot go as one request


def build(cfg: Config, queue: List[Candidate], ctx: Context, tmp_root: Path, rerun: Set[str],
          pdf_changed: Set[str]) -> Built:
    """Prepare every queued paper as a session would, and turn it into one request."""
    out = Built()
    for c in queue:
        tmp = tmp_root / c.item_key
        try:
            got = _one(cfg, c, ctx, tmp, c.item_key in rerun, c.item_key in pdf_changed)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(got, Request):
            out.requests.append(got)
        elif isinstance(got, Outcome):
            out.outcomes.append(got)
        else:
            out.left[c.item_key] = got
    return out


def _one(cfg: Config, c: Candidate, ctx: Context, tmp: Path, rerun: bool, pdf_changed: bool) -> Any:
    o = Outcome(item_key=c.item_key, outcome=FAILED)
    tmp.mkdir(parents=True, exist_ok=True)
    pdf = _prepare(c, tmp, o)
    if pdf is None:
        return o
    if ctx.gate is not None and (result := ctx.gate(c.item_key, pdf)) is not None:
        o.gate, o.gate_score = result
        if o.gate == GATE_HOLDS:
            o.outcome, o.reason = WRONG_PDF, f"attachment gate: title score {o.gate_score} on PDF pp. 1-2"
            return o
    repaired = pdf.read_bytes()
    given = prepare(c.item_key, pdf, tmp, ctx, o)
    if given is None:
        return o
    item = given.ctx
    mode = item.input_mode
    markdown = given.path.read_text(encoding="utf-8", errors="replace") if mode in (MD, MIXED) else None
    attached_pdf = pdf.read_bytes() if mode == MIXED and given.attached else None
    if o.pages and o.pages > MAX_PAGES and mode == PDF:
        return f"{o.pages} pages, over {MAX_PAGES} for one request"
    arm = api_arm(ctx.model, ctx.effort, item.skill_dir or SKILL_DIR, mode)
    system = system_blocks(arm, mode)
    paper = Paper(key=c.item_key, title=c.title, pdf=repaired, sha256_read=o.sha256_read or "", pages=o.pages,
                  markdown=markdown, md_sha256=o.md_sha256, attached=tuple(given.attached),
                  attached_pdf=attached_pdf, extracted_at=utc_iso())
    size = request_bytes(arm, mode, system, paper)
    if size > MAX_REQUEST_BYTES:
        return f"request {size / 1e6:.1f} MB, over {MAX_REQUEST_BYTES / 1e6:.0f} MB"
    # Here, not at the top: experiment.api imports the ingest driver, which imports this module.
    from ..experiment.api import production_output
    est = estimate(mode, system, paper, production_output(cfg, c.item_key))
    meta = {"title": c.title, "mode": mode, "schema": schema_for(given), "markdown_input": item.ingest is not None,
            "sha256_zotero": o.sha256_zotero, "sha256_read": o.sha256_read, "repaired": o.repaired, "pages": o.pages,
            "md_sha256": o.md_sha256, "md_lines": o.md_lines, "pages_attached": list(given.attached),
            "extracted_at": paper.extracted_at, "model": ctx.model, "effort": ctx.effort, "rerun": rerun,
            "pdf_changed": pdf_changed, "gate": o.gate, "gate_score": o.gate_score}
    return Request(c.item_key, params(arm, mode, system, paper), est.usd(ctx.model, True),
                   est.ceiling(ctx.model, True), meta)


def plan_lines(built: Built, fits: List[Request], cap: float) -> List[str]:
    """What the route would send: counts, expected and ceiling cost, the cap, what waits."""
    reqs = built.requests
    lines = [f"Route: batch_api; {len(reqs)} requests: expected ${sum(r.expected_usd for r in reqs):.2f}, at most "
             f"${sum(r.ceiling_usd for r in reqs):.2f} (Batch prices, every reply at max_tokens); cap ${cap:.2f}; "
             f"{len(fits)} fit, {len(reqs) - len(fits)} wait for the next run"]
    by_mode: Dict[str, int] = {}
    for r in reqs:
        by_mode[r.meta["mode"]] = by_mode.get(r.meta["mode"], 0) + 1
    if by_mode:
        lines.append("  input: " + ", ".join(f"{m} {n}" for m, n in sorted(by_mode.items())))
    if built.left:
        lines.append("  not sent (too large for one request): " + examples([f"{k} ({w})" for k, w in built.left.items()]))
    return lines


def dry_plan(cfg: Config, queue: List[Candidate], ctx: Context, usd_total: Optional[float]) -> List[str]:
    """The plan only, for --dry-run: nothing copied, sent or written. Each paper is priced at or above what the
    real run will price it (`_dry_one`). `ctx.gate` is the run's attachment gate, so a paper the real run would hold
    is neither counted nor priced."""
    known = known_pages(cfg.data_dir)
    built = Built()
    for c in queue:
        got = _dry_one(cfg, c, ctx, known)
        if isinstance(got, Request):
            built.requests.append(got)
        elif isinstance(got, Outcome):
            built.outcomes.append(got)
        else:
            built.left[c.item_key] = got
    cap = api_run(cfg, usd_total).cap
    fits, _ = fit(built.requests, cap)
    lines = plan_lines(built, fits, cap)
    guessed = [r.custom_id for r in built.requests if r.meta.get("pages_from_size")]
    if guessed:
        lines.append(f"  pages from the file size (pypdf could not count them), priced high: {examples(guessed)}")
    if built.outcomes:
        lines.append("  not sent: " + examples([f"{o.item_key} ({o.reason})" for o in built.outcomes]))
    pending = BatchStore(cfg.data_dir, KIND).pending()
    if pending:
        lines.append(f"  open batches to collect first: {', '.join(b['batch_id'] for b in pending)}")
    return lines


def known_pages(data_dir: Path) -> Dict[str, int]:
    """Page counts the run log already holds, by the hash of the bytes the session read, so a changed PDF is
    counted again. The highest count seen for a hash, so the price never drops below a real count."""
    out: Dict[str, int] = {}
    try:
        text = (data_dir / "run_log.jsonl").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        if '"pages"' not in raw:
            continue
        try:
            line = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(line, dict):
            continue
        pages, sha = line.get("pages"), line.get("sha256_read")
        if isinstance(pages, int) and pages > 0 and isinstance(sha, str) and sha:
            out[sha] = max(pages, out.get(sha, 0))
    return out


def _count(data: bytes) -> Optional[int]:
    """Pages of the bytes a session would read, or None when pypdf cannot count them."""
    try:
        n = len(PdfReader(io.BytesIO(data)).pages)
    # A parser on arbitrary bytes can raise almost anything; any failure here only means "not counted".
    except Exception:  # noqa: BLE001
        return None
    return n or None


def _dry_one(cfg: Config, c: Candidate, ctx: Context, known: Dict[str, int]) -> Any:
    """A request priced for the plan, an Outcome for a paper the real run would not send, or why it is too large.

    Nothing is copied or repaired on disk. The pages come from the run log when it counted these bytes before,
    else from the Zotero file read in place (repaired in memory when MIME-wrapped, as a session's copy would be),
    else from the file size. The price is the highest of the inputs the real run could end up sending: the
    configured Markdown input, and the whole PDF it falls back to (no Markdown, or a `mixed` page choice it
    rejects), the Markdown counted at a character a byte. So the plan never prices below the real run."""
    o = Outcome(item_key=c.item_key, outcome=FAILED)
    pages = known.get(c.sha256_read or "")
    from_size = False
    size: Optional[int] = None
    if pages is None:
        try:
            data = pdf_bytes(c.pdf_path or "")
        except PdfUnavailable as exc:
            o.outcome, o.reason = SKIPPED, str(exc)
            return o
        size = len(data)
        pages = _count(data)
        if pages is None:
            pages, from_size = min(-(-len(data) // BYTES_PER_PAGE_FLOOR), MAX_PAGES), True
    elif c.pdf_path:
        try:
            # The run sends the repaired bytes of a MIME-wrapped file, which are fewer than the file's.
            size = len(pdf_bytes(c.pdf_path)) if c.mime_wrapped else Path(c.pdf_path).stat().st_size
        except (OSError, PdfUnavailable):
            size = None
    # The gate reads the Zotero file in place; a MIME-wrapped one is only readable once repaired, so it is
    # counted and priced rather than guessed held.
    if ctx.gate is not None and c.pdf_path and not c.mime_wrapped:
        result = ctx.gate(c.item_key, Path(c.pdf_path))
        if result is not None and result[0] == GATE_HOLDS:
            o.outcome, o.reason = WRONG_PDF, f"attachment gate: title score {result[1]} on PDF pp. 1-2"
            return o
    md_chars: Optional[int] = None
    md_path = (ctx.md_paths or {}).get(c.item_key) if ctx.input_mode in (MD, MIXED) else None
    if md_path:
        try:
            md_chars = Path(md_path).stat().st_size
        except OSError:
            md_chars = None
    if md_chars is None and pages > MAX_PAGES:
        return f"{pages} pages, over {MAX_PAGES} for one request"
    if md_chars is None and size is not None:
        # The PDF alone, as the request carries it (its bytes, repaired when MIME-wrapped, as base64), is the least
        # such a request weighs: over the limit, the real run leaves the paper out, so the plan does too.
        sent = -(-size // 3) * 4
        if sent > MAX_REQUEST_BYTES:
            return f"request {sent / 1e6:.1f} MB, over {MAX_REQUEST_BYTES / 1e6:.0f} MB"
    paper = Paper(key=c.item_key, title=c.title, pdf=b"", sha256_read=c.sha256_read or "", pages=pages)
    variants = [(PDF, SKILL_DIR, paper)]
    mode = PDF
    if md_chars is not None:
        mode = ctx.input_mode
        # Every page attached is the most a `mixed` choice can send.
        variants.append((mode, ctx.skill_dir or SKILL_DIR, replace(
            paper, markdown="x" * md_chars, attached=tuple(range(1, pages + 1)) if mode == MIXED else ())))
    # Here, not at the top: experiment.api imports the ingest driver, which imports this module.
    from ..experiment.api import production_output
    output = production_output(cfg, c.item_key)
    expected = ceiling = 0.0
    for m, skill, p in variants:
        est = estimate(m, system_blocks(api_arm(ctx.model, ctx.effort, skill, m), m), p, output)
        expected, ceiling = max(expected, est.usd(ctx.model, True)), max(ceiling, est.ceiling(ctx.model, True))
    return Request(c.item_key, {}, expected, ceiling, {"mode": mode, "pages_from_size": from_size})


Record = Callable[[Any, Context, RunReport, Outcome], None]
Supersede = Callable[[Path, str], Optional[Path]]
Restore = Callable[[Optional[Path], Path, str, Optional[Outcome], bool], bool]


def extract_api(conn: Any, queue: List[Candidate], ctx: Context, report: RunReport, con: Console, cfg: Config,
                held: Optional[Held], api: ApiRun, record: Record, supersede: Supersede, restore: Restore,
                rerun: Set[str], pdf_changed: Set[str]) -> None:
    """Queue, submit, release the lock, poll, take it again, write (module docstring)."""
    store = BatchStore(cfg.data_dir, KIND)
    tmp_root = session_tmp(cfg.data_dir) / ctx.run_id / "api"
    report.route = ROUTE
    try:
        built = build(cfg, queue, ctx, tmp_root, rerun, pdf_changed)
        for o in built.outcomes:
            _show(report, con, o, queue)
            record(conn, ctx, report, o)
        fits, rest = fit(built.requests, api.cap)
        for line in plan_lines(built, fits, api.cap):
            con.line(line)
        # A refusal fallback batch in the same run adds its own.
        report.api_waiting += [r.custom_id for r in rest] + list(built.left)
        if not fits and not store.blocking():
            return
        # A rejected key or a missing package stops the route with its reason, never a traceback; the lock is
        # held again by then, so the run's usual finish still runs under it.
        try:
            client = api.open_client()
            for line in store.reconcile(client):     # intents a cut-off submit left
                (con.error if UNRECONCILED in line else con.line)(line)
            if fits:
                batch_id = store.submit(client, fits, {"run_id": ctx.run_id})
                # The first batch is the run's; a refusal fallback's come after it, within the same cap.
                if report.api_submitted is None:
                    report.api_submitted = batch_id
                else:
                    report.api_more_batches.append(batch_id)
                report.api_ceiling += sum(r.ceiling_usd for r in fits)
                con.line(f"Batch API: submitted {len(fits)} requests, batch {batch_id}; polling every "
                         f"{minutes(api.poll_minutes)} for up to "
                         f"{api.max_wait_hours:g} hours, the library lock released meanwhile")
            ended = _wait_all(store, client, api, held, con)
            for b in ended:
                for reply in collect(client, b):
                    _write(cfg, ctx, conn, report, con, reply, record, supersede, restore, queue)
                store.close(b["batch_id"])
        except (KeyFailure, ApiUnavailable) as exc:
            report.stopped = str(exc)
            con.error(str(exc))
            if held is not None and not held.held:
                held.take(wait=LOCK_WAIT_SECONDS)
            report.api_open = [b["batch_id"] for b in store.pending()]
            return
        report.api_open = [b["batch_id"] for b in store.pending()]
        if report.api_open:
            con.line(f"Batch API: still open, collected by the next run: {examples(report.api_open)}")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


def _wait_all(store: BatchStore, client: Any, api: ApiRun, held: Optional[Held], con: Console) -> List[Dict[str, Any]]:
    """Every open batch that ends within the wait; the lock is released meanwhile and taken again (waiting) after."""
    pending = store.pending()
    if held is not None:
        held.release()
    # No `finally`: a Ctrl-C or a signal while polling ends the run at once, without waiting for the lock again
    # (the run line is still appended then, without the lock: see the driver's run).
    ended = wait_all(client, pending, api)
    if held is not None:
        con.line("Batch API: taking the library lock again to write the records")
        held.take(wait=LOCK_WAIT_SECONDS)
    # Another run may have collected and closed a batch while the lock was free: only those still open are ours.
    still = {b["batch_id"] for b in store.pending()}
    return [b for b in ended if b["batch_id"] in still]


def _show(report: RunReport, con: Console, o: Outcome, queue: List[Candidate]) -> None:
    title = next((c.title for c in queue if c.item_key == o.item_key), "")
    report.outcomes.append(o)
    item(summary.paper_line(o, title, con.paint), problem=o.outcome != OK)


def _write(cfg: Config, ctx: Context, conn: Any, report: RunReport, con: Console, reply: Reply, record: Record,
           supersede: Supersede, restore: Restore, queue: List[Candidate]) -> None:
    """One reply: checked as a session's JSON, settled into out/, recorded in state and the run log."""
    meta, key = reply.meta, reply.custom_id
    out_dir = ctx.data_dir / "out" / ctx.version
    final, log = out_dir / f"{key}.json", ctx.data_dir / "logs" / ctx.version / f"{key}.log"
    o = Outcome(item_key=key, outcome=FAILED, sha256_zotero=meta.get("sha256_zotero"),
                sha256_read=meta.get("sha256_read"), repaired=bool(meta.get("repaired")), pages=meta.get("pages"),
                extracted_at=meta.get("extracted_at"), md_sha256=meta.get("md_sha256"), md_lines=meta.get("md_lines"),
                gate=meta.get("gate"), gate_score=meta.get("gate_score"))
    started = time.monotonic()
    tmp = session_tmp(ctx.data_dir) / ctx.run_id / "api" / key
    # A resumed batch may come from a run on another model or effort: its own are recorded.
    item_ctx = replace(ctx, model=meta.get("model") or ctx.model, effort=meta.get("effort") or ctx.effort)
    with writing(out_dir):
        moved = supersede(out_dir, key) if meta.get("rerun") else None
        try:
            if reply.error is not None or reply.message is None:
                o.reason = reply.error or "no message"
            elif final.exists():
                # Never overwritten, and nothing about the paper: skipped, so it counts toward no hold.
                o.outcome, o.reason = SKIPPED, f"{final} already exists"
            else:
                log.parent.mkdir(parents=True, exist_ok=True)
                _keep_previous_log(log)
                classify_reply(key, item_ctx.model, meta.get("sha256_read") or "", reply.message, tmp, final, log, o,
                               True, meta.get("pages_attached") or (), meta.get("schema"), _amend(meta))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            if meta.get("rerun") and (moved is not None or o.outcome == MODEL_MISMATCH):
                stays = o.outcome == "ok" or restore(moved, out_dir, key, o, bool(meta.get("pdf_changed")))
                if stays and moved is not None:
                    report.superseded.append(f"{key} -> {moved.parent.name}/{moved.name}")
    o.seconds = round(time.monotonic() - started, 1)
    cost = (o.usage or {}).get("total_cost_usd")
    report.api_usd += float(cost) if isinstance(cost, (int, float)) else 0.0
    title = meta.get("title") or next((c.title for c in queue if c.item_key == key), "")
    report.outcomes.append(o)
    item(summary.paper_line(o, title, con.paint), problem=o.outcome != OK)
    record(conn, item_ctx, report, o)


def _amend(meta: Dict[str, Any]) -> Callable[[Path], None]:
    """What `finish` writes for a session, then the route's own two fields."""
    def amend(path: Path) -> None:
        record: Dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
        source = record.get("source")
        if isinstance(source, dict):
            if meta.get("markdown_input"):
                source["input"] = meta.get("mode")
                if meta.get("schema"):
                    source["schema_version"] = meta["schema"]
                if meta.get("mode") == MIXED:
                    source["pages_attached"] = list(meta.get("pages_attached") or ())
            source["route"] = ROUTE
            source["page_coverage"] = NO_COVERAGE
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return amend


def remaining(queue: List[Candidate], report: RunReport) -> List[Candidate]:
    """After a usage limit on the subscription route: the papers never started and the usage-limited ones, in queue
    order (the fallback's batch, `extract_fallback = "batch_api"`)."""
    finished = {o.item_key for o in report.outcomes if o.outcome != "usage_limit"}
    return [c for c in queue if c.item_key not in finished]


__all__ = ["ApiRun", "IN_BATCH", "KIND", "ROUTE", "api_run", "dry_plan", "extract_api", "open_keys", "remaining",
           "with_total"]
