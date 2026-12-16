"""The end of an equations fill run: the terminal report and the run log line. Split from run.py to keep it short."""

from typing import TYPE_CHECKING, Any, Dict, Optional, TextIO

from ..config import Config
from ..console import current, say
from ..ingest.extract import utc_iso
from ..ingest.report import append_log
from .store import CONFIDENCES, STATUSES, Provenance

if TYPE_CHECKING:     # run.py imports this module, so only the type checker reads it back
    from .run import RunTotals

__all__ = ["report", "stored_line"]


def stored_line(by_status: Dict[str, int], by_confidence: Dict[str, int]) -> str:
    """"transcribed 12 (high 10, medium 1, low 1), ambiguous 1": statuses in a fixed order, zeros left out."""
    parts = []
    for status in STATUSES:
        n = by_status.get(status, 0)
        if not n:
            continue
        conf = [f"{c} {by_confidence[c]}" for c in CONFIDENCES if by_confidence.get(c)] if status == STATUSES[0] else []
        parts.append(f"{status} {n}" + (f" ({', '.join(conf)})" if conf else ""))
    return ", ".join(parts) or "none"


def report(cfg: Config, run_id: str, started: str, prov: Provenance, t: "RunTotals",
           render: Optional[Dict[str, Any]], out: TextIO, render_skipped: bool = False) -> None:
    con = current()
    verbose = con is None or con.verbose
    lines = [f"Summary: {t.ok} of {t.batches} sessions ok, {t.equations_ok} equations stored "
             f"({stored_line(t.by_status, t.by_confidence)}), {len(t.dropped)} dropped, {len(t.missing)} missing, "
             f"{t.seconds:.0f}s"]
    if t.stopped:
        lines.append(f"Stopped: {t.stopped}")
    full = list(lines)
    for label, items in (("Failed sessions", t.failed), ("Refused sessions", t.refused), ("Dropped", t.dropped),
                         ("Missing from the output", t.missing), ("Page not rendered", t.page_failed),
                         (f"Skipped, refused on {prov.model} before", t.held)):
        if items:
            lines.append(f"{label}: {len(items)}" + ("" if verbose else " (--verbose lists them)"))
            full.append(f"{label}: {len(items)}")
            block = [f"  {x}" for x in items]
            full += block
            if verbose:
                lines += block
    # One line per refusal fallback model, only when one ran.
    lines += t.fallback.lines("stored")
    full += t.fallback.lines("stored")
    if render is not None:
        r = (f"Render: FAILED: {'; '.join(render['failed'])}" if render.get("failed") else
             f"Render: notes changed {render.get('notes_changed', 0)}; database {render.get('database', '')}")
        lines.append(r)
        full.append(r)
    if render_skipped:
        r = "Render: skipped (--no-render); `zotwise all` renders the stored transcriptions"
        lines.append(r)
        full.append(r)
    usage = (f"Tokens: input {t.usage.get('input_tokens', 0)}, output {t.usage.get('output_tokens', 0)}; "
             f"cost {round(t.usage.get('total_cost_usd', 0), 2)} USD")
    lines.append(usage)
    full.append(usage)
    if not verbose and con is not None:
        con.file_log.info("%s", "\n".join(full))
    say("\n".join(lines), out)
    append_log(cfg.data_dir / "run_log.jsonl", {
        "type": "equations", "run_id": run_id, "started": started, "ended": utc_iso(), "model": prov.model,
        "effort": prov.effort, "skill_hash": prov.skill_hash, "batches": t.batches, "batches_ok": t.ok,
        "equations_ok": t.equations_ok, "stored_by_status": dict(t.by_status),
        "transcribed_by_confidence": dict(t.by_confidence), "dropped": t.dropped, "missing": t.missing,
        "page_failed": t.page_failed, "skipped_refused": t.held, "failed": t.failed, "refused": t.refused,
        "stopped": t.stopped, "usage": dict(t.usage), "seconds": t.seconds,
        "render_failed": (render or {}).get("failed"), "render_skipped": render_skipped,
        **({"route": t.route, "usd_spent": round(t.usd_spent, 4), "batches_open": t.batches_open,
            "over_cap": t.over_cap, "split_papers": t.split_papers, "fell_back": t.fell_back}
           if t.route != "subscription" or t.fell_back or t.collected else {}),
        **({"collected": t.collected} if t.collected else {}),
        **({"refusal_fallback": t.fallback.as_log()} if t.fallback else {})})
