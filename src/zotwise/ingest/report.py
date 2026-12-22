"""Run report and run log; what is printed is in summary.py.

<data_dir>/run_log.jsonl is append-only: one line per paper outcome, one line per run.
It is the one artifact that cannot be recomputed, so it is only ever opened in "a" mode.
"""

import json
from collections import Counter
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..refusal_fallback import Tally, header_line
from ..run_options import override_lines
from .extract import Outcome, utc_iso
from .queue import REASONS, Candidate

QUEUE_SHOWN = 10


def append_log(path: Path, line: Dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line, ensure_ascii=False) + "\n")


@dataclass
class RunReport:
    run_id: str
    version: str
    model: Optional[str]                     # requested for this run: --model, else config.toml's
    dry_run: bool = False
    effort: Optional[str] = None             # requested for this run: --effort, else config.toml's
    configured_model: Optional[str] = None
    configured_effort: Optional[str] = None
    scope: Optional[List[str]] = None        # --collection or scope_collections names
    scope_from_option: bool = False
    scope_items: int = 0                     # library items in those collections and their sub-collections
    scope_eligible: int = 0                  # ... of which eligible now
    outside_scope: List[str] = field(default_factory=list)   # --items papers outside scope_collections
    queue: List[Candidate] = field(default_factory=list)
    ordered: List[Candidate] = field(default_factory=list)   # the whole queue, before --limit
    eligible_total: int = 0
    ineligible: Dict[str, str] = field(default_factory=dict)
    invalid_json: List[str] = field(default_factory=list)
    items_skipped: Dict[str, str] = field(default_factory=dict)
    current_skipped: List[str] = field(default_factory=list)   # rerun --older-only: already at this version
    superseded: List[str] = field(default_factory=list)
    # A rerun's JSON moved back from _superseded/ because its session was stopped before it ended.
    put_back: List[str] = field(default_factory=list)
    outcomes: List[Outcome] = field(default_factory=list)
    stopped: Optional[str] = None
    newly_held: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)             # held after failures
    # Refusals, listed apart from failures.
    newly_refusal_held: List[str] = field(default_factory=list)
    # Held after refusals, not extracted: key to the models held on.
    refusal_held: Dict[str, List[str]] = field(default_factory=dict)
    refused_state: List[Dict[str, Any]] = field(default_factory=list)   # state's refused papers at run end
    gone: List[str] = field(default_factory=list)
    shared: List[str] = field(default_factory=list)
    # Held by the attachment gate before this run, and held during it.
    wrong_pdf: List[str] = field(default_factory=list)
    newly_wrong_pdf: List[str] = field(default_factory=list)
    # Extracted papers queued again because their PDF changed.
    pdf_requeued: List[str] = field(default_factory=list)
    pdf_changed: List[str] = field(default_factory=list)
    model_mismatches: List[Tuple[str, List[str]]] = field(default_factory=list)
    mismatch_changes: List[Tuple[str, List[str]]] = field(default_factory=list)
    render: Optional[Dict[str, Any]] = None
    refs: List[str] = field(default_factory=list)                    # references step summary lines
    refs_plan: Optional[Dict[str, Any]] = None                       # dry run: what the references step would look up
    refs_signal: List[Dict[str, Any]] = field(default_factory=list)  # papers with many unmatched key citations
    refs_signal_rule: Tuple[float, int] = (0.4, 5)                   # its configured share and minimum
    refs_retracted: List[Dict[str, Any]] = field(default_factory=list)   # retracted library papers
    embeddings: List[str] = field(default_factory=list)              # embeddings step summary lines
    embeddings_plan: Optional[str] = None                            # dry run: what the embeddings step would do
    database: Optional[str] = None                                   # a database-only build
    database_why: str = "file was missing"                           # why that build ran
    error: Optional[str] = None                              # an exception that ended the run
    interrupted: Optional[str] = None                        # the signal or Ctrl-C that ended the run
    logged: bool = False                                     # the run's line is in run_log.jsonl
    # Sessions at once, and whether a usage threshold stopped new starts (exit 3).
    workers: int = 1
    caps_line: str = ""          # the task's usage caps in force, for the dry run
    usage_threshold: bool = False
    # The route papers went by, and on the Batch API route the batch submitted, those still open
    # after the wait, and the papers over the cost cap (they wait for the next run); fell_back after a usage limit.
    route: str = "subscription"
    usd_total: Optional[float] = None       # the USD cap in force, for the start line on the Batch API route
    api_submitted: Optional[str] = None
    api_open: List[str] = field(default_factory=list)
    api_waiting: List[str] = field(default_factory=list)
    fell_back: int = 0
    api_usd: float = 0.0                 # what this run's Batch API replies cost (Batch prices)
    # The ceilings of the requests submitted this run (the fallback's batches keep within the rest of the
    # cap), and the fallback's batches after the first.
    api_ceiling: float = 0.0
    api_more_batches: List[str] = field(default_factory=list)
    # The refusal fallback list in use (empty: off), the held papers queued straight to it, its counts.
    fallback: Tuple[Tuple[str, str], ...] = ()
    fallback_direct: Dict[str, str] = field(default_factory=dict)
    refused_over_list: bool = False      # --refused without --model: fallback_direct holds every paper's first model
    fallback_tally: Tally = field(default_factory=Tally)
    fallback_extracted: Dict[str, str] = field(default_factory=dict)   # key -> the fallback model that extracted it

    def fallback_line(self) -> str:
        """The header's `refusal fallback: off`, or the list in use."""
        return header_line(self.fallback)

    def override_lines(self) -> List[str]:
        """Say when this run's model or effort is not the configured one."""
        return override_lines(self.model, self.effort, self.configured_model, self.configured_effort)

    def scope_lines(self) -> List[str]:
        if self.scope is None:
            return []
        source = "--collection" if self.scope_from_option else "scope_collections"
        lines = [f"  {source} {', '.join(self.scope)}: {self.scope_items} items with sub-collections, "
                 f"{self.scope_eligible} eligible"]
        if self.outside_scope:
            lines.append(f"  listed with --items outside scope_collections (extracted anyway): {', '.join(self.outside_scope)}")
        return lines

    def paper_line(self, o: Outcome, model: Optional[str] = None, effort: Optional[str] = None) -> Dict[str, Any]:
        """`model` and `effort`: a refusal fallback session's own; None is the run's."""
        return {"type": "paper", "ts": utc_iso(), "run_id": self.run_id, "skill_version": self.version,
                "model_requested": model or self.model, "effort": effort or self.effort, **asdict(o)}

    def run_line(self, started: str, ended: str) -> Dict[str, Any]:
        """The run's line in run_log.jsonl. `outcome` is `interrupted`, `error` or `completed`; a run a stop rule
        ended (a usage limit, failures in a row, a changed out/) is `completed` with `stopped` set to why, so a
        reader that needs to know filters on `stopped`."""
        counts = Counter(o.outcome for o in self.outcomes)
        outcome = "interrupted" if self.interrupted else "error" if self.error else "completed"
        return {"type": "run", "run_id": self.run_id, "started": started, "ended": ended, "outcome": outcome,
                "interrupted": self.interrupted,
                "skill_version": self.version, "model": self.model, "effort": self.effort,
                "configured_model": self.configured_model, "configured_effort": self.configured_effort,
                "scope": self.scope,
                "queued": [c.item_key for c in self.queue], "outcomes": dict(counts),
                "stopped": self.stopped, "newly_held": self.newly_held,
                "newly_refusal_held": self.newly_refusal_held, "newly_wrong_pdf": self.newly_wrong_pdf,
                "pdf_requeued": self.pdf_requeued,
                "superseded": self.superseded, "put_back": self.put_back,
                "skipped_at_current_version": self.current_skipped,
                "invalid_json_moved": self.invalid_json, "gone_from_zotero": self.gone,
                "metadata_mismatch_changes": self.mismatch_changes, "references": self.refs,
                "references_signal": self.refs_signal,
                "retracted": [r["item_key"] for r in self.refs_retracted], "embeddings": self.embeddings,
                "database": self.database, "render": self.render,
                "error": self.error, **({"workers": self.workers} if self.workers > 1 else {}),
                **({"route": self.route, "batch_submitted": self.api_submitted, "batches_open": self.api_open,
                    "over_cap": self.api_waiting, "fell_back": self.fell_back,
                    # What the Batch API replies of this run cost, read by scripts/auto_run.sh's --usd-total.
                    "usd_spent": round(self.api_usd, 4)}
                   if self.route != "subscription" or self.fell_back else {}),
                # Only when a fallback session or request ran; the weekly note sums these.
                **({"refusal_fallback": self.fallback_tally.as_log(),
                    **({"fallback_batches": self.api_more_batches} if self.api_more_batches else {})}
                   if self.fallback_tally else {})}


def ineligible_counts(report: RunReport) -> List[str]:
    counts = Counter(report.ineligible.values())
    return [f"  {reason}: {counts.get(reason, 0)}" for reason in REASONS]
