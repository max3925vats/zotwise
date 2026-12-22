"""What an ingest run prints: little by default, everything in the run's log, detail behind --verbose.

A header line; one line per finished paper; one line per later step (references, embeddings, render,
database); then a summary of about ten lines. Every other section of the old report prints a one-line count
when non-zero, and in full with --verbose. A dry run still prints its queue: the first 10 entries and a count,
all of it with --verbose. The run log (run_log.jsonl) is unchanged; everything printed also goes to the run's
log file.
"""

from collections import Counter
from typing import Any, Callable, Dict, List, Optional

from ..checks.attachments import NO_TITLE, TITLE_TOO_SHORT
from ..console import cut
from ..refs.command import retracted_line, signal_line
from .extract import FAILED, MODEL_MISMATCH, OK, REFUSED, SKIPPED, WRONG_PDF, Outcome
from .report import QUEUE_SHOWN, RunReport, ineligible_counts
from ..run_lines import start_line

KEYS_SHOWN = 5
TITLE = 60


def capped(keys: List[str], verbose: bool = False) -> str:
    """Keys up to 5, then "+N more"; all of them with --verbose."""
    if not keys:
        return "none"
    if verbose or len(keys) <= KEYS_SHOWN:
        return ", ".join(keys)
    return f"{', '.join(keys[:KEYS_SHOWN])}, +{len(keys) - KEYS_SHOWN} more"


def duration(seconds: float) -> str:
    s = int(round(seconds))
    return f"{s // 60}m {s % 60:02d}s" if s >= 60 else f"{s}s"


def header(r: RunReport) -> List[str]:
    """Run id, papers queued of eligible and skill version; the start line every model run prints (model,
    effort, route, workers, caps); overrides, collections and the refusal fallback when they apply."""
    return [f"Ingest run {r.run_id}: {len(r.queue)} queued of {r.eligible_total} eligible, skill {r.version}",
            start_line(r.model or "", r.effort, r.route or "subscription", _usd(r), r.workers)] + \
        r.override_lines() + r.scope_lines() + _fallback(r)


def _usd(r: RunReport) -> Optional[float]:
    """A USD cap belongs on the start line only on the Batch API route."""
    return r.usd_total if r.route == "batch_api" else None


def _fallback(r: RunReport) -> List[str]:
    """The refusal fallback line only when one is set: off is the default and says nothing new."""
    line = r.fallback_line()
    return [] if line.endswith(": off") else [line]


def queue_lines(r: RunReport) -> List[str]:
    """The queue, for the log of a real run (never printed by default there)."""
    return [f"  {i:>3}. {c.item_key}  {(c.date_added or 'no date')[:10]}  {c.title[:80]}"
            for i, c in enumerate(r.queue, 1)]


def paper_line(o: Outcome, title: str, paint: Callable[[str, Optional[str]], str] = lambda w, m: w) -> str:
    """Outcome, key, short title, time, and the reason when it did not end ok. `paint` colors the outcome
    on a terminal (console.Console.paint); the word itself carries the meaning."""
    mark = "ok" if o.outcome == OK else "warning" if o.outcome in (MODEL_MISMATCH, SKIPPED, REFUSED, WRONG_PDF) \
        else "failed"
    reason = f"  ({o.reason})" if o.reason and o.outcome != OK else ""
    return f"{paint(f'{o.outcome:<14}', mark)} {o.item_key}  {title[:TITLE]}  {duration(o.seconds)}{reason}"


def refs_line(r: RunReport) -> str:
    return "References: " + ("; ".join(r.refs) if r.refs else "not run")


def embeddings_line(r: RunReport) -> str:
    return "Embeddings: " + ("; ".join(r.embeddings) if r.embeddings else "not run")


def _unreadable_part(render: Dict[str, Any]) -> str:
    """The render line's note on records that would not read; a paper the corpus database held keeps its
    concepts from it, so it is not simply skipped."""
    unreadable = render.get("unreadable")
    if not unreadable:
        return ""
    kept = len(render.get("unreadable_kept") or [])
    if kept == len(unreadable):
        return f"; {len(unreadable)} unreadable record(s), concepts kept from the database"
    if kept:
        return f"; {len(unreadable)} unreadable record(s), concepts of {kept} kept from the database"
    return f"; {len(unreadable)} unreadable record(s) skipped"


def render_line(render: Optional[Dict[str, Any]]) -> str:
    if render is None:
        return "Render: not needed (no corpus JSON or note-relevant Zotero field changed since the last render)"
    if "papers" not in render:
        return f"Render: FAILED {render['failed']}"
    return (f"Render: {render['papers']} papers, notes changed {render['notes_changed']}, "
            f"renamed {render['notes_renamed']}; hubs written {render['hubs_written']}, "
            f"renamed {len(render['hubs_renamed'])}, moved {len(render.get('hubs_moved') or [])}, orphans deleted {len(render['hubs_deleted'])}, "
            f"parked {len(render['hubs_parked'])}; index +{len(render['concepts_added'])} "
            f"-{len(render['concepts_removed'])} concepts"
            + _unreadable_part(render)
            + (f"; {len(render['failed'])} failed" if render.get("failed") else ""))


def database_line(r: RunReport) -> Optional[str]:
    if r.render and "database" in r.render:
        return f"Database: {r.render['database']}"
    if r.database is not None:
        return f"Database ({r.database_why}): {r.database}"
    return None


def _section(title: str, rows: List[str], verbose: bool) -> List[str]:
    """A one-line count when non-zero; in full with --verbose."""
    if not rows:
        return []
    if not verbose:
        return [f"{title}: {len(rows)}"]
    return [f"{title}: {len(rows)}"] + [f"  {row}" for row in rows]


def refusal_holds(holds: Dict[str, List[str]]) -> List[str]:
    """Papers held after refusals, each with the models it is held on."""
    return [f"{k} (on {', '.join(m)})" for k, m in sorted(holds.items())]


def summary(r: RunReport, seconds: float, verbose: bool = False) -> List[str]:
    """The end-of-run summary, about ten lines. Each paper counts once, by its last outcome this run (a
    paper refused and then extracted by a refusal fallback model is extracted, and said to be)."""
    finals = list({o.item_key: o for o in r.outcomes}.values())
    by = Counter(o.outcome for o in finals)
    head = (f"Summary: {by[OK]} ok, {by[FAILED]} failed, {by[REFUSED]} refused, {by[MODEL_MISMATCH]} model mismatch"
            f"{'es' if by[MODEL_MISMATCH] != 1 else ''}, {duration(seconds)}")
    lines = [head + (f"; stopped: {r.stopped}" if r.stopped else "")]
    lines += cut([f"  failed {o.item_key}: {o.reason}" for o in finals if o.outcome == FAILED])
    lines += cut([f"  refused {o.item_key}: {o.reason}" for o in finals if o.outcome == REFUSED])
    after = [f"{k} ({m} after a refusal)" for k, m in r.fallback_extracted.items()]
    if after:
        lines.append(f"Extracted by the refusal fallback: {capped(after, verbose)}")
    skipped = [f"{o.item_key} ({o.reason})" for o in r.outcomes if o.outcome == SKIPPED]
    if skipped:
        # Not only bad input: a JSON already there, a run that was stopping, a protected-path change elsewhere.
        # None of these counts as a failure, which is what the label says.
        lines.append(f"Skipped (not counted): {capped(skipped, verbose)}")
    if r.items_skipped:
        # --items or rerun keys this run did not take: the listed papers are the point of such a run.
        listed = [f"{k} ({v})" for k, v in r.items_skipped.items()]
        lines.append(f"Listed but not queued: {len(listed)} ({capped(listed, verbose)})")
    mismatched = [f"{k} ({', '.join(m) or 'none reported'})" for k, m in r.model_mismatches]
    # Refused papers and refusal holds apart from failures and their holds.
    refused = [f"{x['item_key']} ({x['count']} with {x['model']})" for x in r.refused_state]
    for title, keys in (("Held after failures", r.held), ("Refused papers", refused),
                        ("Held after refusals", refusal_holds(r.refusal_held)), ("Model mismatches", mismatched),
                        ("Shared-PDF holds", r.shared), ("Wrong-PDF holds", r.wrong_pdf)):
        if keys:
            lines.append(f"{title}: {len(keys)} ({capped(keys, verbose)})")
    if r.newly_held:
        lines.append(f"Newly held after failures: {capped(r.newly_held, verbose)}")
    if r.newly_refusal_held:
        lines.append(f"Newly held after refusals: {capped(r.newly_refusal_held, verbose)}")
    if r.pdf_requeued:
        lines.append(f"Queued again, PDF changed since extraction: {capped(r.pdf_requeued, verbose)}")
    if r.newly_wrong_pdf:
        lines.append(f"Newly held by the attachment gate (wrong PDF, no session spent): "
                     f"{capped(r.newly_wrong_pdf, verbose)}")
    unreadable = [o.item_key for o in r.outcomes if o.gate == "unreadable"]
    if unreadable:
        lines.append(f"Attachment gate passed on unreadable pages 1-2: {capped(unreadable, verbose)}")
    # No title, or one too short to tell papers apart, passes and is listed.
    untitled = [f"{o.item_key} ({o.gate})" for o in r.outcomes if o.gate in (NO_TITLE, TITLE_TOO_SHORT)]
    if untitled:
        lines.append(f"Attachment gate passed without a usable title: {capped(untitled, verbose)}")
    if r.render and r.render.get("unreadable"):
        # A paper the corpus database already held keeps its concepts in the index and hubs from there; one it
        # never held is left out of them until its record reads again. Either way its note is left as it is.
        kept = set(r.render.get("unreadable_kept") or [])
        both = r.render["unreadable"].items()
        held = [f"{k} ({v})" for k, v in both if k in kept]
        lost = [f"{k} ({v})" for k, v in both if k not in kept]
        if held:
            lines.append("Unreadable records (notes left as they are; the index and hubs keep their concepts from "
                         "the corpus database): " + capped(held, verbose))
        if lost:
            lines.append("Unreadable records skipped (no earlier rows to keep, so not in the index or hubs; notes "
                         "left as they are): " + capped(lost, verbose))
    if r.render and r.render.get("failed"):
        failed = r.render["failed"]
        lines.append(f"Render failures: {capped(failed if isinstance(failed, list) else [str(failed)], verbose)}")
    lines += r.fallback_tally.lines("extracted")
    lines += _other_sections(r, verbose)
    return lines


def _other_sections(r: RunReport, verbose: bool) -> List[str]:
    render = r.render if r.render and "papers" in r.render else {}
    signal = signal_line(r.refs_signal, r.refs_signal_rule).splitlines()[1:]
    retracted = retracted_line(r.refs_retracted).splitlines()[1:]
    out: List[str] = []
    for title, rows in (
            ("Superseded for rerun", r.superseded),
            ("Put back after a stopped rerun session", r.put_back),
            ("Invalid or unverified JSON moved to _invalid/ and requeued", r.invalid_json),
            ("New or changed metadata mismatches", [f"{k} ({', '.join(f)})" for k, f in r.mismatch_changes]),
            ("PDFs changed since extraction", r.pdf_changed),
            ("Items gone from Zotero", r.gone),
            (f"Key citations {r.refs_signal_rule[0]:.0%} or more unmatched ({r.refs_signal_rule[1]} or more citations)",
             [s.strip() for s in signal]),
            ("Library papers OpenAlex marks retracted", [s.strip() for s in retracted]),
            ("Hub files renamed in place", list(render.get("hubs_renamed") or [])),
            ("Hub files moved across the sparse threshold", list(render.get("hubs_moved") or [])),
            ("Canonical spelling changes (hub renames)", list(render.get("canonical_changes") or [])),
            ("Sessions that loaded the user's own setup",
             [f"{o.item_key} ({o.setup_warning})" for o in r.outcomes if o.setup_warning]),
            ("Sessions with tools outside Read, Write, Edit",
             [f"{o.item_key} ({o.tool_warning})" for o in r.outcomes if o.tool_warning])):
        out += _section(title, rows, verbose)
    return out


def dry_run(r: RunReport, verbose: bool = False) -> List[str]:
    """The queue is a dry run's point: the first 10 entries and a count, all with --verbose."""
    shown = r.ordered if verbose else r.ordered[:QUEUE_SHOWN]
    lines = ["DRY RUN: nothing written but this run's log.",
             f"Queue: {len(r.queue)} of {r.eligible_total} eligible (skill {r.version}); whole queue "
             f"{len(r.ordered)}",
             start_line(r.model or "", r.effort, r.route or "subscription", _usd(r), r.workers)]
    # The caps' sources (config table or built in) are a dry run's question; a real run shows the values only.
    lines += ([r.caps_line] if verbose and r.caps_line else []) + _fallback(r)
    lines += r.override_lines() + r.scope_lines()
    if r.fallback_direct:
        # Held for refusals on the run's model, queued straight to a listed one; or a --refused run's papers.
        lines.append(("Refused papers start on: " if r.refused_over_list else
                      "Held for refusals, going straight to the fallback: ") + capped(
            [f"{k} ({m})" for k, m in r.fallback_direct.items()], verbose))
    in_run = {c.item_key for c in r.queue}
    for i, c in enumerate(shown, 1):
        repair = "  [MIME-wrapped, repaired in temp]" if c.mime_wrapped else ""
        mark = "" if c.item_key in in_run else "  (after --limit)"
        lines.append(f"  {i:>3}. {c.item_key}  {(c.date_added or 'no date')[:10]}  {c.title[:80]}{repair}{mark}")
    if len(r.ordered) > len(shown):
        lines.append(f"  +{len(r.ordered) - len(shown)} more (--verbose lists them all)")
    # One line of the non-zero counts; the full table, zeros included, with --verbose.
    counts = ineligible_counts(r)
    if verbose:
        lines += ["Held back, by the first rule that fails:", *counts]
    else:
        nonzero = [c.strip().replace(": ", " ") for c in counts if not c.endswith(": 0")]
        lines.append("Held back, by the first rule that fails: " + (", ".join(nonzero) or "none"))
    held = {k for k, v in r.ineligible.items() if v == 'held'}
    # Each list prints only when it has entries (all of them, "none" included, with --verbose).
    for title, keys in (
            ("Listed but not queued", [f"{k} ({v})" for k, v in r.items_skipped.items()]),
            ("Invalid or unverified JSON that a real run would move to _invalid/ and requeue", r.invalid_json),
            ("Shared-PDF holds", sorted(k for k, v in r.ineligible.items() if v == 'shared_pdf')),
            ("Wrong-PDF holds", sorted(k for k, v in r.ineligible.items() if v == 'wrong_pdf')),
            ("PDF changed since extraction, queued again (held out of the corpus until then)", r.pdf_requeued),
            # Papers held back by a hold this run applies, failures and refusals apart.
            ("Held after failures", [k for k in r.held if k in held]),
            ("Held after refusals", refusal_holds({k: m for k, m in r.refusal_held.items() if k in held}))):
        if keys or verbose:
            lines.append(f"{title}: {capped(list(keys), verbose)}")
    if r.refs_plan is not None:
        why = ", ".join(f"{k} {v}" for k, v in sorted(r.refs_plan.get("openalex_reasons", {}).items()))
        lines.append(f"References (runs on every real run, extracting or not; no network now): OpenAlex "
                     f"lists due for {r.refs_plan['openalex_due']} library items" + (f" ({why})" if why else "")
                     + f", {r.refs_plan['strings_due']} key citation strings to resolve, this run's papers "
                     "first; then the citations table is rebuilt")
    retracted = retracted_line(r.refs_retracted).splitlines()
    if r.refs_retracted or verbose:
        lines += retracted if verbose else retracted[:1]
    if r.embeddings_plan is not None:
        lines.append(f"Embeddings: {r.embeddings_plan}")
    return lines
