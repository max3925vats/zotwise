"""The end of a summaries run: the re-render, and the report with its run log line.
Split from run.py to keep it short; run.py calls `render_after` and `report`."""

from typing import TYPE_CHECKING, Any, Dict, Optional, TextIO

from ..config import Config
from ..console import current, progress, say
from ..ingest import state as st
from ..ingest.report import append_log
from ..ingest.extract import utc_iso
from .store import Provenance

if TYPE_CHECKING:     # run.py imports this module, so only the type checker reads it back
    from .run import RunTotals

__all__ = ["render_after", "report"]


def render_after(cfg: Config) -> Dict[str, Any]:
    """Re-render, so the new text reaches the hubs and the database. Recorded as the last render,
    as ingest records it, so the next ingest owes none."""
    from ..ingest.driver import RENDERED   # the driver imports the whole ingest; only a real run needs it
    from ..ingest.render_step import fingerprint_for, render_corpus
    from ..refs.graph import load_view
    from ..render.zotero_meta import load_snapshot
    snapshot = load_snapshot(cfg.zotero_out_dir / "inventory.json")
    view = load_view(cfg.state_path, cfg.refs_dir)
    fingerprint = fingerprint_for(cfg, {"items": list(snapshot.values())}, view)
    with progress(None, "render"):
        result = render_corpus(cfg, snapshot, view, fingerprint)
    if not result.get("failed"):
        conn = st.connect(cfg.state_path)
        try:
            st.set_meta(conn, RENDERED, fingerprint)
        finally:
            conn.close()
    return result


def _split_line(x: Dict[str, Any]) -> str:
    names = "; ".join(x["isolated"]) or "none"
    return (f"batch {x['batch']} ({x['concepts']} concepts): {x['sessions']} sessions, isolated {len(x['isolated'])}: "
            f"{names}" + (" (stopped before the end)" if x["stopped"] else ""))


def report(cfg: Config, run_id: str, started: str, prov: Provenance, t: "RunTotals",
            render: Optional[Dict[str, Any]], out: TextIO, render_skipped: bool = False) -> None:
    con = current()
    verbose = con is None or con.verbose
    lines = [f"Summary: {t.ok} of {t.batches} batches ok, {t.summaries} summaries and {t.explainers} explainers "
             f"stored, {len(t.dropped)} parts dropped, {len(t.skipped)} skipped, {t.seconds:.0f}s"]
    if t.stopped:
        lines.append(f"Stopped: {t.stopped}")
    full = list(lines)
    for label, items in (("Failed batches", t.failed), ("Refused batches", t.refused), ("Dropped", t.dropped), ("Skipped", t.skipped),
                         (f"Skipped, refused on {prov.model} before", t.held),
                         ("Stored off the length target", t.off_length),
                         ("Refused batches split", [_split_line(x) for x in t.split])):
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
             f"Render: hubs written {render.get('hubs_written', 0)}; database {render.get('database', '')}")
        lines.append(r)
        full.append(r)
    if render_skipped:
        r = "Render: skipped (--no-render); `zotwise all` renders the stored text"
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
        "type": "summaries", "run_id": run_id, "started": started, "ended": utc_iso(), "model": prov.model,
        "effort": prov.effort, "skill_hash": prov.skill_hash, "batches": t.batches, "batches_ok": t.ok,
        "summaries": t.summaries, "explainers": t.explainers, "dropped": t.dropped, "skipped": t.skipped,
        "off_length": t.off_length, "skipped_refused": t.held, "concepts_ok": t.concepts_ok,
        "failed": t.failed, "refused": t.refused, "split": t.split, "stopped": t.stopped, "usage": dict(t.usage), "seconds": t.seconds,
        "render_failed": (render or {}).get("failed"), "render_skipped": render_skipped,
        **({"route": t.route, "usd_spent": round(t.usd_spent, 4), "batches_open": t.batches_open,
            "over_cap": t.over_cap, "fell_back": t.fell_back}
           if t.route != "subscription" or t.fell_back or t.collected else {}),
        **({"collected": t.collected} if t.collected else {}),
        **({"refusal_fallback": t.fallback.as_log()} if t.fallback else {})})
