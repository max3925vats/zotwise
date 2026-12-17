"""`zotwise experiment api`: the extraction experiment on the Messages or Batch API instead of a session.

One Messages request per paper, no tools: the skill as the cached system prompt, the input, the invocation line
(api_request.py). Batch API by default; `--direct` sends one paper's request on its own, streamed (64,000
max_tokens is past the SDK's limit for a request that is not streamed). The reply goes through a session's checks
(api_reply.py). Runs land in `<experiment>/<arm>/<key>.1.json`, the manifest gains one line each (none for a
reply to a run already kept, which would hide it).

Cost: before anything is sent each request is priced (no network) and the run keeps within `api_usd_cap_per_run`,
or `--usd-total` when lower, by the ceiling (every reply at max_tokens): the papers that fit go, in order, and the
rest wait for the next run. A paper whose PDF pages cannot be counted is left out and named, since it could
not be priced or held to the page limit. The submitted batch is stored in `<arm>/batches.jsonl` and polled every `api_batch_poll_minutes` for
up to `api_batch_max_wait_hours` in all, one wait shared by every batch the run waits for; a later run resumes a
batch left open rather than submitting its papers again. The library lock is taken twice, briefly: once to read the
API key, so a run that cannot start never touches the Keychain, and then only while results are written (lock_waiting:
a held lock is waited for), so a long Batch wait never blocks the match. The API key comes from the Keychain into
memory only (triage's apikey.py), never printed or stored.
"""

import hashlib
import shutil
import sys
import time
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO, Tuple

from ..batch_api import minutes
from ..checks.pages import PdfUnavailable, pdf_bytes
from ..config import Config
from ..console import alert, cut, examples, say
from ..console import item as item_line
from ..discovery.triage.apikey import KeyFailure, check_not_expired, guarded
from ..discovery.triage.batch import ApiUnavailable, default_client, wait_ended
from ..discovery.triage.prices import UnknownModel, price_for
from ..ingest.extract import FAILED, REFUSED, Outcome, utc_iso, utc_stamp
from ..ingest.input_modes import MIXED, PDF
from ..ingest.queue import Candidate
from ..ingest.skill import skill_version
from ..ingest.transcript import read_transcript
from ..lock import LIBRARY, LOCK_WAIT_SECONDS, LockHeld, locks
from ..exit_codes import EXIT_LOCK, EXIT_UNREACHABLE
from ..render.errors import RenderError
from ..ingest.page_choice import choose_pages, subset_pdf
from .api_batches import BATCHES, append, pending, reconcile_all, submit, waiting_keys
from .api_reply import classify_reply
from .api_request import ESTIMATE_NOTE, MAX_PAGES, MAX_REQUEST_BYTES, Estimate, Paper, api_arm, estimate, params, \
    request_bytes, system_blocks
from .plan import MANIFEST, Arm, PlanError, check_name, done, papers, run_paths
from .run import _inventory, manifest_line
from ..session_tmp import session_tmp
from ..skill_api import pdf_pages



@dataclass(frozen=True)
class ApiOptions:
    name: str
    input: str = PDF
    items: Optional[List[str]] = None
    collections: Optional[List[str]] = None
    skill_dir: Optional[Path] = None
    model: Optional[str] = None
    effort: Optional[str] = None
    usd_total: Optional[float] = None
    direct: bool = False
    dry_run: bool = False


def production_output(cfg: Config, key: str) -> Optional[int]:
    """Output tokens of the production session that wrote the paper's current record (its transcript in
    logs/<pinned version>/), for the expected cost; None when there is none."""
    log = cfg.data_dir / "logs" / skill_version() / f"{key}.log"
    if not log.exists():
        return None
    value = read_transcript(log.read_text(encoding="utf-8", errors="replace")).usage.get("output_tokens")
    return int(value) if isinstance(value, (int, float)) else None


def _paper(cfg: Config, c: Candidate, mode: str, md_path: Optional[str]) -> Tuple[Optional[Paper], Optional[str], str]:
    """(paper, reason it is left out, the page-choice line for mixed)."""
    try:
        data = pdf_bytes(c.pdf_path or "")
    except PdfUnavailable as exc:
        return None, str(exc), ""
    sha = hashlib.sha256(data).hexdigest()
    p = Paper(key=c.item_key, title=c.title, pdf=data, sha256_read=sha, pages=pdf_pages(data))
    if p.pages is None:
        # Priced at no pages, it could pass the cost cap and MAX_PAGES unseen.
        return None, "pages could not be counted", ""
    if p.pages > MAX_PAGES:
        return None, f"{p.pages} pages, over {MAX_PAGES}", ""
    if md_path:
        raw = Path(md_path).read_bytes()
        p = replace(p, markdown=raw.decode("utf-8", errors="replace"), md_sha256=hashlib.sha256(raw).hexdigest())
    if mode != MIXED:
        return p, None, ""
    try:
        choice = choose_pages(data, cfg.check_unreadable_min_chars, cfg.check_unreadable_max_bad_share)
    except ValueError as exc:
        return None, str(exc), ""
    if choice.left_out:
        return None, f"{choice.left_out}, {len(choice.pages)} of {choice.total} pages ({choice.share:.0%})", \
            choice.line()
    return replace(p, attached=choice.pages, attached_pdf=subset_pdf(data, choice.pages)), None, choice.line()


def run_api(cfg: Config, opts: ApiOptions, client: Any = None, sleep: Optional[Callable[[float], None]] = None,
            clock: Optional[Callable[[], float]] = None, out: Optional[TextIO] = None,
            today: Optional[date] = None) -> int:
    out = out or sys.stdout
    try:
        name = check_name(opts.name)
        arm = api_arm(opts.model or cfg.model or "", opts.effort or cfg.effort, opts.skill_dir, opts.input)
        price_for(arm.model)
        inventory = _inventory(cfg)
        chosen, left, markdown = papers(inventory["items"], inventory.get("collections") or [], opts.items,
                                        opts.collections, opts.input != PDF, cfg.docling_page_marker)
    except (PlanError, UnknownModel, RenderError, OSError, ValueError) as exc:
        alert(f"{exc}; nothing sent", out)
        return 1
    root = cfg.data_dir / "experiments" / name
    folder = root / arm.name
    pending = waiting_keys(folder)
    system = system_blocks(arm, opts.input)
    batch = not opts.direct
    todo: List[Tuple[Paper, Estimate]] = []
    lines = [f"Experiment {name}, API arm {arm.name}: input {opts.input}, model {arm.model}, effort {arm.effort}, "
             f"skill {arm.skill} {arm.skill_version} ({arm.skill_hash[:8]}, skill and preamble) from {arm.skill_dir}",
             f"Route: {'Batch API' if batch else 'direct, streamed'}; one request per paper, no tools, max_tokens "
             f"{64000:,}, adaptive thinking, effort {arm.effort}"]
    rows: List[str] = []         # one per paper, cut to a few on the terminal
    for c in chosen:
        if done(root, arm, c.item_key, 1):
            rows.append(f"  {c.item_key}: already done")
            continue
        if c.item_key in pending:
            rows.append(f"  {c.item_key}: in a submitted batch, collected when it ends")
            continue
        p, why, choice = _paper(cfg, c, opts.input, markdown[c.item_key].path if c.item_key in markdown else None)
        if p is None:
            left[c.item_key] = why or "not readable"
            if choice:
                rows.append(f"  {c.item_key}: {choice}")
            continue
        size = request_bytes(arm, opts.input, system, p)
        if size > MAX_REQUEST_BYTES:
            left[c.item_key] = f"request {size / 1e6:.1f} MB, over 30 MB"
            continue
        est = estimate(opts.input, system, p, production_output(cfg, c.item_key))
        todo.append((p, est))
        parts = [f"PDF {p.pages or '?'} pages"]
        if p.markdown is not None:
            parts.append(f"Markdown {len(p.markdown.encode('utf-8')):,} bytes")
        if choice:
            parts.append(f"attached {choice}")
        rows.append(f"  {c.item_key}: {'; '.join(parts)}; request {size / 1e6:.2f} MB; input about "
                     f"{est.input_tokens:,} tokens + system {est.system_tokens:,}; expected "
                     f"${est.usd(arm.model, batch):.2f}, at most ${est.ceiling(arm.model, batch):.2f}")
    lines += cut(rows)
    cap = cfg.api_usd_cap_per_run if opts.usd_total is None else min(opts.usd_total, cfg.api_usd_cap_per_run)
    lines.append(ESTIMATE_NOTE)
    lines.append(f"{len(todo)} requests to send: expected ${sum(e.usd(arm.model, batch) for _, e in todo):.2f}, "
                 f"at most ${sum(e.ceiling(arm.model, batch) for _, e in todo):.2f} "
                 f"({'Batch' if batch else 'list'} prices); cap ${cap:.2f}")
    if left:
        lines.append("Left out: " + examples([f"{k} ({why})" for k, why in left.items()]))
    say("\n".join(lines), out)
    # Before the dry-run return, so a dry run refuses what the run would refuse.
    if opts.direct and len(todo) > 1:
        alert("--direct is for a one-paper trial: name one paper; nothing sent", out)
        return 1
    if opts.dry_run:
        say("DRY RUN: nothing sent, nothing written but this run's log.", out)
        return 0
    fits = _fit(todo, arm.model, batch, cap)
    if len(fits) < len(todo):
        alert(f"{len(fits)} of {len(todo)} requests fit within the ${cap:.2f} cap by the ceiling; the other "
              f"{len(todo) - len(fits)} wait for the next run", out)
    try:
        check_not_expired(cfg.anthropic_key_expires, today or date.today())
        if client is None:
            # The key is read only once the library lock is ours, so a run that cannot start never touches the
            # Keychain. The lock is let go again at once: it is held only while results are written, so a long
            # Batch wait never blocks another run.
            with locks(cfg.data_dir, (LIBRARY,), f"experiment api {name}", lambda m: say(m, out),
                       wait=LOCK_WAIT_SECONDS):
                client = default_client()
        return _send(cfg, arm, opts.input, system, fits, root, client, batch, sleep or time.sleep,
                     clock or time.monotonic, out)
    except LockHeld as exc:
        alert(f"{exc}", out)
        return EXIT_LOCK
    except KeyFailure as exc:
        alert(f"{exc}", out)
        return EXIT_UNREACHABLE
    except ApiUnavailable as exc:
        alert(f"{exc}", out)
        return 1
    except Exception as exc:   # noqa: BLE001  (re-raised unless the SDK raised it)
        if not _sdk_error(exc):
            raise
        # A network or server error from the SDK is one line, not a traceback; a sent batch resumes by its id.
        alert(f"Anthropic API: {type(exc).__name__}: {exc}; the same command resumes", out)
        return 1


def _sdk_error(exc: BaseException) -> bool:
    """True for an error the anthropic SDK raised (imported only here, as the route that needs it does)."""
    try:
        import anthropic  # noqa: PLC0415
    except ImportError:
        return False
    return isinstance(exc, anthropic.APIError)


def _fit(todo: List[Tuple[Paper, Estimate]], model: str, batch: bool, cap: float) -> List[Paper]:
    total, kept = 0.0, []
    for p, e in todo:
        if total + e.ceiling(model, batch) > cap:
            break
        total += e.ceiling(model, batch)
        kept.append(p)
    return kept


def _send(cfg: Config, arm: Arm, mode: str, system: List[Dict[str, Any]], todo: List[Paper], root: Path,
          client: Any, batch: bool, sleep: Callable[[float], None], clock: Callable[[], float], out: TextIO) -> int:
    folder = root / arm.name
    run_id = utc_stamp()
    counts: Dict[str, int] = {}
    reconcile_all(folder, client, lambda line: say(line, out))     # intents a cut-off submit left
    # One wait for the whole run, shared by every batch it waits for (resumed or submitted), as the production
    # rounds share theirs: N open batches wait api_batch_max_wait_hours in all, not N times that one after another.
    # A batch reached once it is spent is still looked at once. The wait starts at the first poll.
    full = cfg.api_batch_max_wait_hours * 3600
    first: List[float] = []
    run_clock = clock

    def timed() -> float:
        now = run_clock()
        if not first:
            first.append(now)
        return now

    def left() -> float:
        return full if not first else max(0.0, full - (timed() - first[0]))

    for b in pending(folder):
        say(f"Batch API: resuming batch {b['batch_id']} ({len(b['papers'])} requests); polling every "
            f"{minutes(cfg.api_batch_poll_minutes)} for up to {cfg.api_batch_max_wait_hours:g} hours in all", out)
        _collect(cfg, arm, mode, b, root, client, sleep, timed, run_id, counts, out, left())
    stamped = [replace(p, extracted_at=utc_iso()) for p in todo]
    if stamped and not batch:
        p = stamped[0]
        with guarded(client.messages.stream, **params(arm, mode, system, p)) as stream:
            message = stream.get_final_message()
        _write(cfg, arm, root, [(p.key, _meta(p), message, None)], "direct", None, run_id, counts, out)
    elif stamped:
        requests = [{"custom_id": p.key, "params": params(arm, mode, system, p)} for p in stamped]
        row = submit(folder, client, requests, {p.key: _meta(p) for p in stamped})
        say(f"Batch API: submitted {len(stamped)} requests, batch {row['batch_id']}; polling every "
            f"{minutes(cfg.api_batch_poll_minutes)} for up to "
            f"{cfg.api_batch_max_wait_hours:g} hours in all (a stopped run resumes it by id)", out)
        _collect(cfg, arm, mode, row, root, client, sleep, timed, run_id, counts, out, left())
    say(f"Experiment API run {run_id}: " + (", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                                             or "nothing to send"), out)
    # A refused paper counts as failed, as in the other Batch arms: a script or the app must not read it as clean.
    return 1 if counts.get(FAILED) or counts.get(REFUSED) else 0


def _meta(p: Paper) -> Dict[str, Any]:
    """What a resumed batch needs to check and record each reply."""
    return {"sha256_read": p.sha256_read, "pages": p.pages, "md_sha256": p.md_sha256,
            "pages_attached": list(p.attached), "extracted_at": p.extracted_at, "title": p.title}


def _get(obj: Any, name: str, default: Any = None) -> Any:
    return obj.get(name, default) if isinstance(obj, dict) else getattr(obj, name, default)


def _collect(cfg: Config, arm: Arm, mode: str, row: Dict[str, Any], root: Path, client: Any,
             sleep: Callable[[float], None], clock: Callable[[], float], run_id: str, counts: Dict[str, int],
             out: TextIO, max_wait: float) -> None:
    """`max_wait`: the seconds left of the run's one wait."""
    batch_id = row["batch_id"]
    if not wait_ended(client, batch_id, sleep, clock, max_wait=max_wait, poll_minutes=cfg.api_batch_poll_minutes):
        alert(f"Batch API: batch {batch_id} has not ended; the next run resumes it by id", out)
        return
    got: List[Tuple[str, Dict[str, Any], Any, Optional[str]]] = []
    seen = set()
    for item in guarded(client.messages.batches.results, batch_id):
        key = str(_get(item, "custom_id"))
        if key not in row["papers"] or key in seen:
            continue
        seen.add(key)
        result = _get(item, "result")
        kind = _get(result, "type")
        got.append((key, row["papers"][key], _get(result, "message") if kind == "succeeded" else None,
                    None if kind == "succeeded" else f"batch result {kind}"))
    got += [(k, m, None, "no batch result") for k, m in row["papers"].items() if k not in seen]
    _write(cfg, arm, root, got, "batch", batch_id, run_id, counts, out)
    append(root / arm.name / BATCHES, {"batch_id": batch_id, "closed_at": utc_iso()})


def _write(cfg: Config, arm: Arm, root: Path, got: List[Tuple[str, Dict[str, Any], Any, Optional[str]]], route: str,
           batch_id: Optional[str], run_id: str, counts: Dict[str, int], out: TextIO) -> None:
    """Every reply of one round, under the library lock (waited for when held)."""
    with locks(cfg.data_dir, (LIBRARY,), f"experiment api {root.name}", lambda m: say(m, out), wait=LOCK_WAIT_SECONDS):
        for key, meta, message, error in got:
            final, log = run_paths(root, arm, key, 1)
            o = Outcome(item_key=key, outcome=FAILED, sha256_read=meta["sha256_read"], pages=meta["pages"],
                        extracted_at=meta["extracted_at"], md_sha256=meta.get("md_sha256"))
            if final.exists():
                # The kept run stays the one the report counts: a manifest line for this reply would be the
                # run's latest and hide it, whatever the reply says.
                counts["already kept"] = counts.get("already kept", 0) + 1
                item_line(f"{'already kept':<14} {key}  {str(meta.get('title') or '')[:60]}  (this reply is "
                          f"not recorded)", out)
                continue
            if error is not None or message is None:
                o.reason = error or "no message"
            else:
                classify_reply(key, arm.model, meta["sha256_read"], message, session_tmp(cfg.data_dir) / "experiments" / root.name / key, final, log, o,
                               route == "batch", meta.get("pages_attached") or ())
            counts[o.outcome] = counts.get(o.outcome, 0) + 1
            line = manifest_line(o, key, 1, arm, run_id)
            line.update({"seconds": None, "route": route, "batch_id": batch_id,
                         "pages_attached": meta.get("pages_attached") or None,
                         # the stored JSON cites paper pages; the report maps only lines without this
                         "pages_mapped": True if meta.get("pages_attached") else None,
                         "stop_reason": _get(message, "stop_reason") if message is not None else None})
            append(root / MANIFEST, line)
            reason = f"  ({o.reason})" if o.reason and o.outcome != "ok" else ""
            item_line(f"{o.outcome:<14} {key}  {str(meta.get('title') or '')[:60]}{reason}", out, problem=o.outcome != "ok")
        shutil.rmtree(session_tmp(cfg.data_dir) / "experiments" / root.name, ignore_errors=True)

