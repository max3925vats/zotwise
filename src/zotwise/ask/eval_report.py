"""`zotwise ask eval report --name N` and the run's `report.md`.

A table, one row per question, then each question's flags in words, then the run's totals. Questions with
`premise: partial` get a table of their own, as the answer keys ask; `design_only` questions are marked, their
must-cite column empty. Nothing here grades a fact.
"""

import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from ..config import Config
from .common import Refusal, connect_ro
from .eval_checks import STOPPED, Checked, check, flags
from .eval_set import Question, load_questions
from .eval_session import NOT_RUN, SKIPPED
from .eval_store import QUESTIONS_COPY, REPORT_FILE, read_run
from .eval_stream import Stream, read_stream

HEAD = ("| Q | type | outcome | skill | links | invented | http | must-cite | should-cite | trace | em dashes "
        "| tool calls | notes read | PDF pages |")
RULE = "|" + "---|" * 14
# Outcomes of questions no session answered: they are listed, never rated.
NOT_SENT = (NOT_RUN, SKIPPED)


def _key_of(cfg: Config) -> Tuple[Dict[str, str], Optional[str]]:
    """Note path to item key for the extracted papers, and why it is empty when the database cannot be read."""
    try:
        conn = connect_ro(cfg.corpus_db_path)
    except Refusal as exc:
        return {}, str(exc)
    try:
        rows = conn.execute("SELECT item_key, note_path FROM papers WHERE note_path IS NOT NULL").fetchall()
    except sqlite3.Error as exc:
        return {}, f"corpus database unreadable: {exc}"
    finally:
        conn.close()
    return {r["note_path"]: r["item_key"] for r in rows}, None


def _stream(folder: Path, qid: int) -> Stream:
    path = folder / f"{qid}.jsonl"
    return read_stream(path.read_text(encoding="utf-8", errors="replace") if path.exists() else "")


def _row(q: Question, outcome: str, c: Optional[Checked]) -> str:
    if c is None:
        return f"| {q.id} | {q.type} | {outcome} |" + " |" * 11
    if c.stopped:
        # A stopped answer: the outcome and the tool calls only.
        return f"| {q.id} | {q.type} | {outcome} |" + " |" * 8 + f" {sum(c.tools.values())} | | |"
    must = "design only" if q.design_only else (f"{sum(c.groups_met)}/{len(c.groups_met)}" if c.groups_met else "")
    should = f"{len(c.should_found)}/{len(q.should_cite)}" if q.should_cite else ""
    allowed = sum(1 for _, ok in c.http if ok)
    http = f"{len(c.http)}" + (f" ({len(c.http) - allowed} not allowed)" if len(c.http) > allowed else "")
    tools = sum(c.tools.values())
    return (f"| {q.id} | {q.type} | {outcome} | {'yes' if c.skill_used else 'no'} | {c.links} | {len(c.invented)} "
            f"| {http} | {must} | {should} | {'yes' if c.trace else 'no'} | {c.em_dashes} | {tools} "
            f"| {len(c.notes_read)} | {len(c.pdf_pages)} |")


def checked_run(cfg: Config, folder: Path) -> Tuple[Dict[str, Any], List[Question], Dict[int, Dict[str, Any]],
                                                    Dict[int, Checked], Optional[str]]:
    """One run folder read and checked: run.json, its questions, the per-question records, each answer's checks,
    and why cited keys could not be resolved (None when they could).

    Raises:
        FileNotFoundError: When the folder has no run.json.
        EvalSetError: When its questions.yaml cannot be read.
    """
    run = read_run(folder)
    questions = load_questions(folder / QUESTIONS_COPY)
    by_id = {q.id: q for q in questions}
    records: Dict[int, Dict[str, Any]] = {r["id"]: r for r in run.get("questions", [])}
    key_of, unreadable = _key_of(cfg)
    asked = [q for q in questions if q.id in records]
    streams = {q.id: _stream(folder, q.id) for q in asked}
    checked: Dict[int, Checked] = {}
    for q in asked:
        answer_file = folder / f"{q.id}.md"
        if not answer_file.exists():
            continue
        earlier = []
        f = q
        while f.follows is not None and f.follows in by_id:
            f = by_id[f.follows]
            earlier.append(streams.get(f.id) or _stream(folder, f.id))
        checked[q.id] = check(q, answer_file.read_text(encoding="utf-8"), streams[q.id], earlier, key_of,
                              cfg.vault_root.name, stopped=records[q.id]["outcome"] in STOPPED)
    return run, questions, records, checked, unreadable


def report_text(cfg: Config, folder: Path) -> str:
    """The report for one run folder.

    Raises:
        FileNotFoundError: When the folder has no run.json.
        EvalSetError: When its questions.yaml cannot be read.
    """
    run, questions, records, checked, unreadable = checked_run(cfg, folder)
    asked = [q for q in questions if q.id in records]
    lines = [f"# Ask eval {run.get('name')}", "",
             f"Model {run.get('model')} ({run.get('model_from')}), effort {run.get('effort')} "
             f"({run.get('effort_from')}), subscription. Skill {str(run.get('skill_hash'))[:8]} "
             f"(commit {run.get('skill_commit') or 'unknown'}) from {run.get('skill_dir')}.",
             f"Corpus built {run.get('corpus_built_at')}, schema {run.get('corpus_schema_version')}. "
             f"Started {run.get('started')}, ended {run.get('ended') or 'not recorded'}"
             + (f"; stopped: {run['stopped']}" if run.get("stopped") else "") + ".",
             "Code checks only: links, must-cite keys, trace, em dashes, tool use. Facts and pass or fail are "
             "graded by hand."]
    if unreadable:
        lines.append(f"Cited keys not resolved: {unreadable}")
    main = [q for q in asked if q.premise != "partial"]
    partial = [q for q in asked if q.premise == "partial"]
    lines += ["", HEAD, RULE] + [_row(q, records[q.id]["outcome"], checked.get(q.id)) for q in main]
    if partial:
        lines += ["", "## Partial premise (scored apart)", "", HEAD, RULE]
        lines += [_row(q, records[q.id]["outcome"], checked.get(q.id)) for q in partial]
    lines += ["", "## Flags", ""]
    for q in asked:
        rec = records[q.id]
        said = []
        if rec["outcome"] != "ok" or rec.get("reason"):
            said.append(f"{rec['outcome']}" + (f": {rec['reason']}" if rec.get("reason") else ""))
        c = checked.get(q.id)
        if c is not None:
            said += flags(q, c)
            if c.stopped:
                said.append("no link, trace or em-dash check: the answer text is not the model's")
            if c.cited:
                said.append("cited " + ", ".join(c.cited))
            if c.pdf_pages:
                said.append("PDF pages " + "; ".join(c.pdf_pages))
        if rec.get("tool_warning"):
            said.append(rec["tool_warning"])
        if rec.get("setup_warning"):
            said.append(f"user setup showed up: {rec['setup_warning']}")
        lines.append(f"- Q{q.id}: " + ("; ".join(said) if said else "no flags"))
    lines += ["", "## Totals", ""] + _totals(asked, records, checked)
    return "\n".join(lines) + "\n"


def _totals(recorded: List[Question], records: Dict[int, Dict[str, Any]],
            checked: Dict[int, Checked]) -> List[str]:
    """The run's totals. The rates are over the questions sent: one a usage stop never started, or one skipped
    because the question it follows failed, says nothing about the skill, so it gets a line of its own instead.
    Every sent question stays in the denominators, so one whose answer file is missing counts as not met rather
    than shrinking the base the rate is read against."""
    asked = [q for q in recorded if records[q.id]["outcome"] not in NOT_SENT]
    not_sent = [q for q in recorded if records[q.id]["outcome"] in NOT_SENT]
    outcomes: Dict[str, int] = {}
    tokens: Dict[str, float] = {}
    for r in records.values():
        outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        for k, v in (r.get("usage") or {}).items():
            if isinstance(v, (int, float)):
                tokens[k] = tokens.get(k, 0) + v
    tools: Dict[str, int] = {}
    for c in checked.values():
        for k, v in c.tools.items():
            tools[k] = tools.get(k, 0) + v
    # A question with no answer file has none of its must-cite groups met.
    groups = [m for q in asked for m in (checked[q.id].groups_met if q.id in checked else [False] * len(q.must_cite))]
    not_stopped = [q for q in asked if records[q.id]["outcome"] not in STOPPED]
    missing = [q.id for q in asked if q.id not in checked]
    return [
        "- Outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(outcomes.items())),
        f"- Not sent: {len(not_sent)}"
        + (f" ({', '.join(f'Q{q.id} ' + records[q.id]['outcome'] for q in not_sent)})" if not_sent else ""),
        f"- No answer file: {len(missing)} of {len(asked)} asked"
        + (f" ({', '.join(f'Q{i}' for i in missing)})" if missing else ""),
        f"- Skill used: {sum(1 for c in checked.values() if c.skill_used)} of {len(asked)} asked",
        f"- Links: {sum(c.links for c in checked.values())} obsidian, "
        f"{sum(len(c.invented) for c in checked.values())} invented, "
        f"{sum(len(c.relabelled) for c in checked.values())} relabelled, {sum(len(c.http) for c in checked.values())} http",
        f"- Must-cite groups met: {sum(groups)} of {len(groups)}",
        f"- Trace lines: {sum(1 for q in not_stopped if q.id in checked and checked[q.id].trace)} of "
        f"{len(not_stopped)} asked and not stopped; em dashes: "
        f"{sum(c.em_dashes for c in checked.values())}",
        "- Tool calls: " + (", ".join(f"{k} {v}" for k, v in sorted(tools.items())) or "none"),
        f"- Notes read: {sum(len(c.notes_read) for c in checked.values())}; PDF page calls: "
        f"{sum(len(c.pdf_pages) for c in checked.values())}",
        "- Tokens: " + (", ".join(f"{k} {round(v, 4) if k == 'total_cost_usd' else int(v)}"
                                  for k, v in sorted(tokens.items())) or "none reported"),
    ]


def write_report(cfg: Config, folder: Path) -> Path:
    path = folder / REPORT_FILE
    path.write_text(report_text(cfg, folder), encoding="utf-8")
    return path

