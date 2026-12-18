"""The weekly run's note, notification and `weekly` run log line. Standard library only.

Everything here is built from what this run left on disk: the lines of `run_log.jsonl` started at or after the
run's start, the step results scripts/weekly_run.sh recorded (read from auto_run.log and exit codes by
scripts/weekly_report.py), and the paper note names for wikilinks (from corpus.sqlite, else the notes). Never
from a command's terminal output.
"""

import json
import re
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

# Adding the ticked papers comes first after the preconditions, so this week's ingest sees them. It never stops
# the run: when it fails its status is `failed` and the ticks wait for the next run.
STEPS = ("preconditions", "add_ticked", "ingest", "consolidate", "summaries", "equations", "check", "render")
TITLES = {"preconditions": "Preconditions", "add_ticked": "Add ticked papers", "ingest": "Ingest",
          "consolidate": "Consolidate",
          "summaries": "Summaries", "equations": "Equations fill", "check": "Check", "render": "Render"}
# Equation fill statuses and confidences, in the order the note lists them.
EQ_STATUSES = ("transcribed", "ambiguous", "not_on_page", "unreadable")
EQ_CONFIDENCES = ("high", "medium", "low")
_KEY = re.compile(r"^zotero_key:\s*['\"]?([A-Z0-9]{8})['\"]?\s*$", re.MULTILINE)
HEAD_BYTES = 4096       # the frontmatter sits at the top of a note
KEYS_SHOWN = 5          # keys listed in full up to this many, then "+N more" (as the run summaries do)


@dataclass
class Week:
    """What this run's run log lines say, summed over its ingest batches and summaries runs."""
    ok: List[str] = field(default_factory=list)
    failed: List[str] = field(default_factory=list)
    refused: List[str] = field(default_factory=list)
    held: List[str] = field(default_factory=list)
    merges_applied: int = 0
    merges_pending: int = 0
    summaries: int = 0
    explainers: int = 0
    summaries_run_ids: List[str] = field(default_factory=list)
    equations_by_status: Dict[str, int] = field(default_factory=dict)
    equations_by_confidence: Dict[str, int] = field(default_factory=dict)
    # The check step: suspects new this run, and flagged rows in the papers it checked.
    check_ran: bool = False
    new_suspects: List[str] = field(default_factory=list)
    flagged_rows: int = 0
    flagged_keys: List[str] = field(default_factory=list)
    # Rows citing only pages the PDF does not have (outcome page_out_of_range), in the papers the check ran on.
    out_of_range_rows: int = 0
    out_of_range_keys: List[str] = field(default_factory=list)
    # The refusal fallback's counts per step, then per model: [sent, stored, still refused].
    fallback: Dict[str, Dict[str, List[int]]] = field(default_factory=dict)
    # Papers refused this week and then extracted, with the model that extracted them.
    after_refusal: Dict[str, str] = field(default_factory=dict)
    # The concept map: hubs placed by this run's renders, and the hubs unplaced after the last one (None: no map).
    map_placed: int = 0
    map_by_meaning: int = 0     # of map_placed, hubs the second pass placed by meaning
    map_unplaced: Optional[int] = None
    # US dollars the week's Batch API runs spent, from their run log lines.
    usd_spent: float = 0.0
    # Runs started by hand while the weekly run was going, described; they are counted in the totals above too.
    hand_runs: List[str] = field(default_factory=list)
    # Keys the newest corpus database build of the week skipped (from its `corpus-db` line): the database it
    # left is incomplete until a build loads them.
    db_skipped: List[str] = field(default_factory=list)


def read_lines(run_log: Path) -> List[Dict[str, Any]]:
    if not run_log.exists():
        return []
    out = []
    for line in run_log.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue        # a cut line never stops the report
        if isinstance(event, dict):
            out.append(event)
    return out


def _keys(value: Any) -> List[str]:
    return [str(x) for x in value] if isinstance(value, list) else []


def _int(value: Any) -> int:
    if isinstance(value, list):
        return len(value)
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def week_of(lines: Sequence[Dict[str, Any]], since: str) -> Week:
    """The ingest, consolidate and summaries lines started at or after `since` (ISO UTC; one format compares as
    strings), and the paper lines of those ingest runs."""
    w = Week()
    runs = set()
    for e in lines:
        if str(e.get("started") or "") < since:
            continue
        kind = e.get("type")
        _add_fallback(w, FALLBACK_STEPS.get(str(kind)), e.get("refusal_fallback"))
        spent = e.get("usd_spent")
        if isinstance(spent, (int, float)) and not isinstance(spent, bool):
            w.usd_spent += float(spent)
        if kind == "run":
            runs.add(e.get("run_id"))
            w.held += _keys(e.get("newly_held")) + _keys(e.get("newly_refusal_held"))
        elif kind == "consolidate":
            w.merges_applied += _int(e.get("applied"))
            w.merges_pending += _int(e.get("pending"))
        elif kind == "summaries":
            w.summaries += _int(e.get("summaries"))
            w.explainers += _int(e.get("explainers"))
            w.summaries_run_ids.append(str(e.get("run_id")))
        elif kind == "corpus-db":
            # Lines come in time order, so the newest build's says what the week left.
            w.db_skipped = _keys(e.get("skipped"))
        elif kind == "map-place":
            w.map_placed += _int(e.get("placed"))
            w.map_by_meaning += _int(e.get("by_meaning"))
            w.map_unplaced = _int(e.get("unplaced"))
        elif kind == "check":
            w.check_ran = True
            w.new_suspects += [k for k in _keys(e.get("new_suspects")) if k not in w.new_suspects]
            w.flagged_rows += _int(e.get("flagged_rows"))
            w.flagged_keys += [k for k in _keys(e.get("flagged_keys")) if k not in w.flagged_keys]
            w.out_of_range_rows += _int(e.get("page_out_of_range_rows"))
            w.out_of_range_keys += [k for k in _keys(e.get("page_out_of_range_keys")) if k not in w.out_of_range_keys]
        elif kind == "equations":
            for target, counts in ((w.equations_by_status, e.get("stored_by_status")),
                                   (w.equations_by_confidence, e.get("transcribed_by_confidence"))):
                for k, v in (counts.items() if isinstance(counts, dict) else ()):
                    target[str(k)] = target.get(str(k), 0) + _int(v)
    for e in lines:
        if e.get("type") != "paper" or e.get("run_id") not in runs:
            continue
        key, outcome = str(e.get("item_key")), e.get("outcome")
        bucket = {"ok": w.ok, "failed": w.failed, "refused": w.refused}.get(str(outcome))
        if bucket is not None and key not in bucket:
            bucket.append(key)
        if outcome == "ok" and key in w.refused:
            w.after_refusal[key] = str(e.get("model_requested") or "another model")
    # A paper refused and then extracted (by a refusal fallback model) is listed as ingested only.
    w.refused = [k for k in w.refused if k not in w.ok]
    return w


_STAMP = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) (.*)$")
_BATCH_START = re.compile(r"^(batch: |group \d+ of )")
_BATCH_END = re.compile(r"^(batch result: |group \d+ result: |stop: |done: )")
# auto_run.log stamps have whole seconds and a run line's start follows its batch's start line, so a run counts
# as inside a batch a little either side of it.
SPAN_SLACK = timedelta(seconds=3)
# The run log line types auto_run.sh batches write, and what the note calls each.
BATCH_KINDS = {"run": "ingest", "summaries": "summaries", "equations": "equations fill"}


def batch_spans(auto_log_lines: Sequence[str]) -> List[Tuple[datetime, datetime]]:
    """The time spans of auto_run.sh batches (aware datetimes) from auto_run.log lines: from a batch's start line
    to the line that ends it (its result, a stop, done, or the next batch's start; the last line when none)."""
    spans: List[Tuple[datetime, datetime]] = []
    begin: Optional[datetime] = None
    last: Optional[datetime] = None
    for raw in auto_log_lines:
        found = _STAMP.match(raw.strip())
        if not found:
            continue
        try:
            at = datetime.strptime(found.group(1), "%Y-%m-%d %H:%M:%S").astimezone()
        except ValueError:
            continue
        last = at
        text = found.group(2)
        if _BATCH_START.match(text):
            if begin is not None:
                spans.append((begin, at))
            begin = at
        elif _BATCH_END.match(text) and begin is not None:
            spans.append((begin, at))
            begin = None
    if begin is not None and last is not None:
        spans.append((begin, last))
    return spans


def _started(e: Dict[str, Any]) -> Optional[datetime]:
    try:
        return datetime.fromisoformat(str(e.get("started")).replace("Z", "+00:00"))
    except ValueError:
        return None


def mark_hand_runs(w: Week, lines: Sequence[Dict[str, Any]], since: str,
                   spans: Optional[Sequence[Tuple[datetime, datetime]]]) -> None:
    """Names the ingest, summaries and equations runs started at or after `since` outside every batch of the
    weekly run, so the note can say they overlapped it. They stay in the week's counts: the weekly run's own steps
    carry no run id, so they cannot be told apart to take out. `spans` None (no auto_run.log to read) names none."""
    if spans is None:
        return
    for e in lines:
        kind = BATCH_KINDS.get(str(e.get("type")))
        at = _started(e)
        if kind is None or at is None or str(e.get("started") or "") < since:
            continue
        if any(b - SPAN_SLACK <= at <= f + SPAN_SLACK for b, f in spans):
            continue
        spent = e.get("usd_spent")
        usd = float(spent) if isinstance(spent, (int, float)) and not isinstance(spent, bool) else 0.0
        if kind == "ingest":
            outcomes = e.get("outcomes")
            what = f"{sum(_int(v) for v in outcomes.values()) if isinstance(outcomes, dict) else 0} papers"
        elif kind == "summaries":
            what = f"{_int(e.get('summaries'))} summaries"
        else:
            what = f"{_int(e.get('equations_ok'))} equations"
        w.hand_runs.append(f"{kind}, {what}, ${usd:.2f}")


# The run log line types that carry `refusal_fallback`, by the step they belong to.
FALLBACK_STEPS = {"run": "ingest", "consolidate": "consolidate", "summaries": "summaries", "equations": "equations"}


def _add_fallback(w: Week, step: Optional[str], entries: Any) -> None:
    if step is None or not isinstance(entries, list):
        return
    for x in entries:
        if not isinstance(x, dict):
            continue
        counts = w.fallback.setdefault(step, {}).setdefault(str(x.get("model")), [0, 0, 0])
        for i, k in enumerate(("sent", "ok", "refused")):
            counts[i] += _int(x.get(k))


def fallback_lines(w: Week, step: str) -> List[str]:
    """One line per model when a refusal fallback ran in this step, none otherwise."""
    return [f"Refusal fallback ({m}): {n[0]} sent, {n[1]} stored, {n[2]} still refused"
            for m, n in w.fallback.get(step, {}).items()]


def note_names(paper_dir: Path, keys: Sequence[str], corpus_db: Optional[Path] = None,
               vault_root: Optional[Path] = None) -> Dict[str, str]:
    """Item key -> paper note name (file stem). Read from the corpus database's `note_path` when it names a note
    that is still there, since walking every note in a large vault is slow; any key it lacks (a paper ingested
    since the last build, a note renamed since, no database at all) is found by each note's `zotero_key`
    frontmatter line."""
    wanted = set(keys)
    found: Dict[str, str] = {}
    if not wanted:
        return found
    if corpus_db is not None and vault_root is not None:
        found.update(_names_from_corpus(corpus_db, vault_root, wanted))
    wanted -= set(found)
    if not wanted or not paper_dir.is_dir():
        return found
    for note in paper_dir.rglob("*.md"):
        try:
            with note.open("rb") as fh:
                head = fh.read(HEAD_BYTES).decode("utf-8", errors="replace")
        except OSError:
            continue
        match = _KEY.search(head)
        if match and match.group(1) in wanted:
            found.setdefault(match.group(1), note.stem)
    return found


def _names_from_corpus(corpus_db: Path, vault_root: Path, wanted: Set[str]) -> Dict[str, str]:
    """The keys' note names from corpus.sqlite, opened read-only; none when it is missing or cannot be read."""
    if not corpus_db.is_file():
        return {}
    marks = ",".join("?" * len(wanted))
    try:
        with closing(sqlite3.connect(f"{corpus_db.resolve().as_uri()}?mode=ro", uri=True)) as con:
            rows = con.execute(f"SELECT item_key, note_path FROM papers WHERE item_key IN ({marks})",
                               sorted(wanted)).fetchall()
    except sqlite3.Error:
        return {}
    return {str(key): Path(path).stem for key, path in rows
            if isinstance(path, str) and path and (vault_root / path).is_file()}


def _listed(keys: Sequence[str]) -> str:
    shown = ", ".join(keys[:KEYS_SHOWN])
    return shown + (f" +{len(keys) - KEYS_SHOWN} more" if len(keys) > KEYS_SHOWN else "")


def _counted(label: str, keys: Sequence[str]) -> str:
    return f"{label}: {len(keys)}" + (f" ({_listed(keys)})" if keys else "")


def equations_line(w: Week) -> str:
    """"Equations filled: 14 (transcribed 12: high 10, medium 1, low 1; ambiguous 2)"."""
    total = sum(w.equations_by_status.values())
    parts = []
    for status in EQ_STATUSES:
        n = w.equations_by_status.get(status, 0)
        if not n:
            continue
        conf = [f"{c} {w.equations_by_confidence[c]}" for c in EQ_CONFIDENCES if w.equations_by_confidence.get(c)]
        parts.append(f"{status} {n}" + (f": {', '.join(conf)}" if status == "transcribed" and conf else ""))
    return f"Equations filled: {total}" + (f" ({'; '.join(parts)})" if parts else "")


def check_line(w: Week) -> str:
    """"Check: 1 new suspects, 3 flagged rows" with the keys of each."""
    if not w.check_ran:
        return "Check: not run"
    line = f"Check: {len(w.new_suspects)} new suspects, {w.flagged_rows} flagged rows" + (
        f", {w.out_of_range_rows} rows citing pages the PDF lacks" if w.out_of_range_rows else "")
    parts = [f"new suspects {_listed(w.new_suspects)}" if w.new_suspects else "",
             f"flagged in {_listed(w.flagged_keys)}" if w.flagged_keys else "",
             f"page out of range in {_listed(w.out_of_range_keys)}" if w.out_of_range_keys else ""]
    parts = [p for p in parts if p]
    return line + (f" ({'; '.join(parts)})" if parts else "") + \
        (" (`uv run zotwise check --suspects`)" if w.new_suspects else "")


# The why of a step a signal stopped starts so (`stopped by SIGTERM (...)`, `stopped by Ctrl-C`); the run stopped
# there, whatever an earlier step said. A tuple, as str.startswith takes one.
SIGNAL_WHY = ("stopped by SIG", "stopped by Ctrl-C")
# What resumes a run a signal stopped: nothing does on its own.
RESUME = "run `scripts/weekly_run.sh --now`"
# A signal during the note step, after every step had its result: the run counts as it stands.
DURING_NOTE = "stopped during the note"


def during_note_line(sig: str) -> str:
    """The note's line under its outcome after a signal during the note step."""
    return (f"Stopped during the note by {sig}: every step had its result, so the outcome stands and nothing needs "
            "running again.")


def during_note_notification(text: str, sig: str) -> str:
    return f"{text}; {DURING_NOTE} ({sig})"


def mark_during_note(text: str, sig: str) -> str:
    """The note with the line after its outcome line (once); at the end when it has none."""
    line = during_note_line(sig)
    if line in text:
        return text
    lines = text.split("\n")
    for i, said in enumerate(lines):
        if said.startswith("Outcome: "):
            return "\n".join(lines[:i + 1] + [line] + lines[i + 1:])
    return text.rstrip("\n") + "\n\n" + line + "\n"


def outcome(steps: Dict[str, Dict[str, str]]) -> Dict[str, Optional[str]]:
    """Completed, failed at the first step that broke (its exit code recorded), or stopped at the first step
    that stopped, with why. A step a signal stopped comes first, as the run ended there and its end line already
    says stopped; then a step that broke, as something broke whatever stopped before it. A partial consolidate
    (some parts applied, not all) stops the run as a stopped step does, or fails it when its exit code says it
    broke. A failed add_ticked records no code: its ticks wait for the next run, so it fails nothing."""
    for name in STEPS:
        step = steps.get(name) or {}
        if step.get("status") == "stopped" and str(step.get("why") or "").startswith(SIGNAL_WHY):
            return {"outcome": "stopped", "step": name, "why": step.get("why")}
    for name in STEPS:
        step = steps.get(name) or {}
        if step.get("code"):
            return {"outcome": "failed", "step": name, "why": step.get("why") or "no reason recorded",
                    "code": step.get("code")}
    for name in STEPS:
        step = steps.get(name) or {}
        if step.get("status") in ("stopped", "partial"):
            return {"outcome": "stopped", "step": name, "why": step.get("why") or "no reason recorded"}
    return {"outcome": "completed", "step": None, "why": None}


def end_line(out: Dict[str, Optional[str]]) -> str:
    """What follows `end: ` in weekly_run.log: the outcome, and for a failed run the step and its exit code
    (`failed (consolidate exited 1)`), which the status reads as an error without opening the note."""
    if out["outcome"] == "failed" and out.get("step") and out.get("code"):
        return f"failed ({out['step']} exited {out['code']})"
    return str(out["outcome"])


def notification(w: Week, concepts_refused: int, out: Dict[str, Optional[str]]) -> str:
    """One line, such as "Scheduled ingest: 6 papers, 2 summaries, 1 refused"."""
    parts = [f"{len(w.ok)} papers", f"{w.summaries} summaries"]
    if w.merges_applied:
        parts.append(f"{w.merges_applied} merges")
    refused = len(w.refused) + concepts_refused
    if refused:
        parts.append(f"{refused} refused")
    if out["outcome"] == "completed":
        return "Scheduled ingest: " + ", ".join(parts)
    done = len(w.ok) or w.summaries or w.merges_applied or refused
    counts = f" ({', '.join(parts)})" if done else ""
    why = str(out["why"] or "")
    if why.startswith(SIGNAL_WHY):
        # Nothing resumes it: the line says what does.
        return f"Scheduled ingest {why} at {out['step']}{counts}; {RESUME}"
    return f"Scheduled ingest {out['outcome']}: {why}{counts}"


def _local(iso: str) -> str:
    try:
        return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return iso


def _pct(value: Any) -> str:
    return f"{value:g}%" if isinstance(value, (int, float)) else "unknown"


def _when(reading: Dict[str, Any]) -> str:
    """When a usage reading was taken, when known."""
    return f" (read {reading['at']})" if reading.get("at") else ""


def note_text(started: str, ended: str, steps: Dict[str, Dict[str, str]], w: Week, links: Dict[str, str],
              refused_lines: Sequence[str], usage_before: Dict[str, Any], usage_after: Dict[str, Any],
              logs: Sequence[str], waiting: Sequence[str] = (), open_batches: Sequence[str] = (),
              fallback_on: bool = False, logs_line: str = "",
              previous: Optional[Dict[str, str]] = None) -> str:
    """`waiting`: one line per paper saved from discovery and waiting for a PDF; `open_batches`: the Batch API
    batches left open. Each heading is left out when there are none.
    `fallback_on`: extract_refusal_models is set, so the note does not say refused papers never go on.
    `logs_line`: the logs' size and whether transcripts wait to be slimmed, first under Logs.
    `previous`: the run before, when it ended without an end line (previous_without_end)."""
    out = outcome(steps)
    date = _local(started)[:10]
    said = "completed" if out["outcome"] == "completed" else f"{out['outcome']} at {out['step']}: {out['why']}"
    lines = ["---", "type: weekly-run", f"date: {date}", f"outcome: {out['outcome']}", "---",
             f"# Scheduled ingest {date}", "",
             f"Started {_local(started)}, ended {_local(ended)}.", f"Outcome: {said}."]
    if str(out["why"] or "").startswith(SIGNAL_WHY):
        lines.append(f"Nothing resumes it on its own: {RESUME}.")
    if previous:
        # The last line is not when the run died: the steps write little to weekly_run.log while they run.
        last = previous["last_line_at"]
        if last[:10] == previous["started"][:10]:
            last = last[11:]
        lines.append(f"Last run, started {previous['started']}, ended without an end line; its last line in "
                     f"weekly_run.log was at {last}.")
    lines += ["", "## Steps", ""]
    for name in STEPS:
        step = steps.get(name) or {"status": "not reached"}
        why = f" ({step['why']})" if step.get("why") else ""
        lines.append(f"- {TITLES[name]}: {step.get('status')}{why}")
    if w.hand_runs:
        n = len(w.hand_runs)
        lines.append(f"- {n} hand run{'s' if n > 1 else ''} overlapped the scheduled ingest ({'; '.join(w.hand_runs)}); "
                     "counted above")
    if w.db_skipped:
        lines.append(f"- corpus database incomplete: {len(w.db_skipped)} skipped ({_listed(w.db_skipped)})")
    linked = [(f"[[{links[k]}]]" if k in links else k)
              + (f" ({w.after_refusal[k]} after a refusal)" if k in w.after_refusal else "") for k in w.ok]
    lines += ["", "## Papers", "", f"Ingested: {len(w.ok)}" + (f": {', '.join(linked)}" if linked else ""),
              "", _counted("Failed", w.failed), _counted("Refused", w.refused), _counted("Held", w.held)]
    if w.refused and not fallback_on:
        lines.append("Refused papers are never sent to another model automatically.")
    elif w.refused:
        lines.append("Refused papers held on the run's model go to extract_refusal_models.")
    lines += fallback_lines(w, "ingest")
    if waiting:
        lines += ["", "## Saved from discovery, waiting for a PDF", "", *waiting]
    if open_batches:
        lines += ["", "## Batch API batches still open", "", *open_batches]
    lines += ["", "## Consolidate", "", f"Merges applied: {w.merges_applied}; pending review: {w.merges_pending}"
              + (" (`uv run zotwise merges review`)" if w.merges_pending else ""), *fallback_lines(w, "consolidate"),
              *([] if w.map_unplaced is None else
                ["", "## Concept map", "", f"Map: {w.map_placed} new hubs placed ({w.map_by_meaning} by meaning), "
                 f"{w.map_unplaced} unplaced"
                 + (" (listed in Map.md)" if w.map_unplaced else "")]),
              "", "## Summaries", "", f"Summaries written: {w.summaries}; explainers written: {w.explainers}",
              *fallback_lines(w, "summaries")]
    if refused_lines:
        lines += ["", "Concepts refused this run, with the retry command (as `summaries status` gives it):", "",
                  "```", *refused_lines, "```"]
    lines += ["", "## Equations", "", equations_line(w), *fallback_lines(w, "equations")]
    lines += ["", "## Check", "", check_line(w)]
    lines += ["", "## Usage", "",
              f"5-hour window: {_pct(usage_before.get('five'))} before{_when(usage_before)}, "
              f"{_pct(usage_after.get('five'))} after{_when(usage_after)}",
              f"Weekly window: {_pct(usage_before.get('weekly'))} before{_when(usage_before)}, "
              f"{_pct(usage_after.get('weekly'))} after{_when(usage_after)}",
              f"Spent on the Batch API: ${w.usd_spent:.2f}"
              + (" (hand runs overlapping the scheduled ingest are counted in it)" if w.hand_runs else ""),
              "", "## Logs", "", *([logs_line, ""] if logs_line else []), *[f"- `{p}`" for p in logs], ""]
    return "\n".join(lines)


def weekly_line(started: str, ended: str, steps: Dict[str, Dict[str, str]], w: Week, concepts_refused: int,
                usage_before: Dict[str, Any], usage_after: Dict[str, Any], note: str) -> Dict[str, Any]:
    """The one `weekly` line in run_log.jsonl: step outcomes and counts, for a later run or a later review."""
    out = outcome(steps)
    return {"type": "weekly", "started": started, "ended": ended, "outcome": out["outcome"],
            "stopped_at": out["step"], "reason": out["why"],
            "steps": {name: steps.get(name) or {"status": "not reached"} for name in STEPS},
            "papers_ok": w.ok, "papers_failed": w.failed, "papers_refused": w.refused, "papers_held": w.held,
            "merges_applied": w.merges_applied, "merges_pending": w.merges_pending, "summaries": w.summaries,
            "explainers": w.explainers, "concepts_refused": concepts_refused,
            "equations_filled": w.equations_by_status, "equations_confidence": w.equations_by_confidence,
            "check_new_suspects": w.new_suspects, "check_flagged_rows": w.flagged_rows,
            "check_page_out_of_range_rows": w.out_of_range_rows,
            "usage_before": usage_before, "usd_spent": round(w.usd_spent, 4),
            "usage_after": usage_after, "note": note,
            # Only when a refusal fallback ran this week, and when the corpus database was left incomplete.
            **({"refusal_fallback": w.fallback} if w.fallback else {}),
            **({"corpus_db_skipped": w.db_skipped} if w.db_skipped else {})}


# A weekly_run.log line: `YYYY-MM-DD HH:MM:SS message`.
_LOG_LINE = re.compile(r"^(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}) (.*)$")
_PID = re.compile(r"; pid (\d+)$")
WEEKLY_START = "start: weekly run"

# A block with no pid and no end line, started after the last boot, may still be a live run until it is this old:
# no weekly run lasts two days, waits included. The status reads it the same way.
OPEN_MAX_S = 48 * 3600


def previous_without_end(lines: Sequence[str], alive: Callable[[int], bool],
                         booted: Optional[float] = None, now: Optional[float] = None) -> Optional[Dict[str, str]]:
    """The last run in these weekly_run.log lines, when its block has no end line and it is certainly stopped, as
    the status reads it: it started before the machine last booted (`booted`, seconds since the epoch: a restart
    killed it, and a new process may hold its pid), or the process its start line names is gone, or its start line
    names none (written before the script recorded it) and it began over two days before `now` (default: now).
    {"started", "last_line_at"}, local times as the log writes them. None when it ended, may still be running, or
    there is none."""
    starts = [i for i, line in enumerate(lines) if (m := _LOG_LINE.match(line)) and m.group(2).startswith(WEEKLY_START)]
    if not starts:
        return None
    block = [m for line in lines[starts[-1]:] if (m := _LOG_LINE.match(line))]
    if any(m.group(2).startswith("end: ") for m in block):
        return None
    pid = _PID.search(block[0].group(2))
    started = datetime.strptime(block[0].group(1), "%Y-%m-%d %H:%M:%S").timestamp()
    named = {"started": block[0].group(1), "last_line_at": block[-1].group(1)}
    if booted is not None and started < booted:
        return named
    if pid is None:
        at = time.time() if now is None else now
        return named if at - started > OPEN_MAX_S else None
    return None if alive(int(pid.group(1))) else named
