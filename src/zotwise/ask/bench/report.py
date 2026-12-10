"""`zotwise ask bench paperqa report --name N`: `report.md` for a PaperQA2 run, beside ask-library's.

The same code checks as ask eval's report where they apply: outcome, papers cited, must-cite groups, should-cite
keys, em dashes. The papers cited are the item keys of the contexts the answer cites (each context names its
`<ITEMKEY>.pdf`). Obsidian links, the trace line and the skill check do not apply (PaperQA2 writes its own
citations) and show as n/a. A corpus difference section says which papers one tool could cite and the other
not, and whether a must-cite key is among them. Nothing here grades a fact.
"""

import json
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TextIO, Tuple

from ...config import Config
from ...console import alert, say
from ..common import Refusal, connect_ro
from ..eval_checks import EM_DASH, Checked
from ..eval_report import checked_run
from ..eval_run import run_dir
from ..eval_set import EvalSetError, Question, load_questions
from ..eval_store import QUESTIONS_COPY, REPORT_FILE
from .index import read_index_record
from .ledger import TARGET_USD, ledger_path, ledger_total
from .run import LEFT_OUT

NA = "n/a"


@dataclass
class PqaAnswer:
    """One question's graded PaperQA2 answer, checked."""

    q: Question
    record: Dict[str, Any]
    text: str = ""
    cited: List[str] = field(default_factory=list)
    groups_met: List[bool] = field(default_factory=list)
    should_found: List[str] = field(default_factory=list)
    em_dashes: int = 0


@dataclass
class AskAnswer:
    """ask-library's answer to the same question, from whichever of the runs set beside it answered."""

    run: str
    outcome: str
    checked: Optional[Checked]
    cost: Optional[float]


def cited_keys(session: Dict[str, Any]) -> List[str]:
    """Item keys of the contexts the answer cites, in the order the session lists them."""
    out: List[str] = []
    for c in session.get("contexts") or []:
        key = c.get("item_key") or str(c.get("name") or "").split(" ")[0]
        if c.get("used") and key and key not in out:
            out.append(key)
    return out


def pqa_answer(folder: Path, q: Question, rec: Dict[str, Any]) -> PqaAnswer:
    a = PqaAnswer(q, rec)
    graded = rec.get("graded_file")
    if not graded:
        return a
    session_file = folder / (graded[:-3] + ".json")
    try:
        session = json.loads(session_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        session = {}
    a.text = str(session.get("answer") or "")
    a.cited = cited_keys(session)
    cited = set(a.cited)
    a.groups_met = [bool(cited & set(g)) for g in q.must_cite]
    a.should_found = [k for k in q.should_cite if k in cited]
    a.em_dashes = a.text.count(EM_DASH)
    return a


def ask_side(cfg: Config, names: Sequence[str]) -> Tuple[Dict[int, AskAnswer], Dict[str, Optional[str]]]:
    """Per question, ask-library's answer: the first run (in the order given) where it was answered, else the
    first run that asked it. Also each run's corpus build time."""
    out: Dict[int, AskAnswer] = {}
    built: Dict[str, Optional[str]] = {}
    for name in names:
        try:
            run, _questions, records, checked, _unreadable = checked_run(cfg, run_dir(cfg, name))
        except (FileNotFoundError, EvalSetError):
            built[name] = None
            continue
        built[name] = run.get("corpus_built_at")
        for qid, r in records.items():
            cost = (r.get("usage") or {}).get("total_cost_usd")
            have = out.get(qid)
            if have is None or (have.outcome != "ok" and r["outcome"] == "ok"):
                out[qid] = AskAnswer(name, r["outcome"], checked.get(qid), cost)
    return out, built


def _must(q: Question, met: List[bool]) -> str:
    return "design only" if q.design_only else (f"{sum(met)}/{len(met)}" if met else "")


def _attempts(rec: Dict[str, Any]) -> str:
    return "; ".join(f"{a['model'].split(',')[0]} {a['outcome']} ${a['usd']:.2f}" for a in rec.get("attempts") or [])


def _per_question(answers: List[PqaAnswer]) -> List[str]:
    lines = ["| Q | type | outcome | graded | attempts (model, outcome, cost) | calls | summary refusals | cited "
             "| must-cite | should-cite | em dashes | links, trace, skill |", "|" + "---|" * 12]
    for a in answers:
        r = a.record
        tries = r.get("attempts") or []
        lines.append(f"| {a.q.id} | {a.q.type} | {r['outcome']} | {r.get('graded') or ''}"
                     f"{' (both shown)' if r.get('both_shown') else ''} | {_attempts(r)} "
                     f"| {sum(t['calls'] for t in tries)} | {', '.join(t['summary_refusals'] for t in tries)} "
                     f"| {', '.join(a.cited)} | {_must(a.q, a.groups_met)} "
                     f"| {f'{len(a.should_found)}/{len(a.q.should_cite)}' if a.q.should_cite else ''} "
                     f"| {a.em_dashes} | {NA} |")
    return lines


def _corpus_difference(cfg: Config, index: Dict[str, Any], built: Dict[str, Optional[str]],
                       questions: List[Question], ask: Dict[int, AskAnswer]) -> List[str]:
    lines = [f"- PaperQA2 index: corpus built {index.get('corpus_built_at')}, {index.get('papers_indexed')} papers"]
    lines += [f"- ask-library {name}: corpus built {at or 'unknown (run not found)'}" for name, at in built.items()]
    must = {k for q in questions for g in q.must_cite for k in g}
    keys = set(index.get("item_keys") or [])
    left_out = {str(r.get("item_key")) for r in index.get("left_out") or []}
    earliest = min((at for at in built.values() if at), default=None)
    added: List[str] = []
    if earliest:
        try:
            conn = connect_ro(cfg.corpus_db_path)
            try:
                added = [r["item_key"] for r in conn.execute(
                    "SELECT item_key FROM papers WHERE extracted_at > ? ORDER BY item_key", (earliest,))]
            finally:
                conn.close()
        except (Refusal, sqlite3.Error) as exc:
            lines.append(f"- Papers extracted since ask-library's corpus: unknown ({exc})")
    cited_by_ask = {k for a in ask.values() if a.checked for k in a.checked.cited}
    gone = sorted(cited_by_ask - keys - left_out) if keys else []

    def listed(label: str, ks: Sequence[str]) -> str:
        hit = sorted(set(ks) & must)
        return (f"- {label}: {len(ks)}" + (f" ({', '.join(sorted(ks))})" if ks else "")
                + (f"; must-cite keys among them: {', '.join(hit)}" if hit else ""))

    lines.append(listed("Extracted after ask-library's corpus was built (ask-library could not cite them)", added))
    lines.append(listed("Left out of the PaperQA2 index (PaperQA2 could not cite them)", sorted(left_out)))
    if keys:
        lines.append(listed("Cited by ask-library but not in the PaperQA2 index's corpus", gone))
    return lines


def _side_by_side(answers: List[PqaAnswer], ask: Dict[int, AskAnswer]) -> List[str]:
    lines = ["| Q | PaperQA2 outcome | must-cite | cited | cost | ask-library outcome | must-cite | cited "
             "| cost |", "|" + "---|" * 9]
    for a in answers:
        tries = a.record.get("attempts") or []
        b = ask.get(a.q.id)
        c = b.checked if b else None
        lines.append(f"| {a.q.id} | {a.record['outcome']} | {_must(a.q, a.groups_met)} | {', '.join(a.cited)} "
                     f"| ${sum(t['usd'] for t in tries):.2f} API "
                     f"| {f'{b.outcome} ({b.run})' if b else 'not asked'} "
                     f"| {_must(a.q, c.groups_met) if c else ''} | {', '.join(c.cited) if c else ''} "
                     f"| {f'${b.cost:.2f} subscription' if b and b.cost is not None else ''} |")
    return lines


def _totals(cfg: Config, run: Dict[str, Any], answers: List[PqaAnswer]) -> List[str]:
    by_model: Dict[str, float] = {}
    for a in answers:
        for t in a.record.get("attempts") or []:
            m = t["model"].split(",")[0]
            by_model[m] = by_model.get(m, 0.0) + t["usd"]
    main = run.get("models", {}).get("answer")
    graded = [a.record.get("graded") for a in answers]
    total = ledger_total(ledger_path(cfg))
    return [f"- Answered on {main}: {sum(1 for g in graded if g == main)}",
            f"- Answered on the re-run: {sum(1 for g in graded if g and g != main)}",
            f"- Refused on both: {sum(1 for a in answers if a.record['outcome'] == 'refused on both')}",
            "- Other outcomes: " + (", ".join(f"Q{a.q.id} {a.record['outcome']}" for a in answers
                                             if a.record.get("graded") is None
                                             and a.record["outcome"] != "refused on both") or "none"),
            f"- Left out: {', '.join(str(k) for k in sorted(LEFT_OUT))} (need data PaperQA2 does not have); "
            f"pass count out of {len(answers)}",
            "- Cost by model: " + (", ".join(f"{m} ${v:.2f}" for m, v in sorted(by_model.items())) or "none")
            + f"; this run ${float((run.get('totals') or {}).get('usd') or 0):.2f}",
            f"- Benchmark ledger total ${total:.2f} against the ${TARGET_USD:.0f} target"]


def report_text(cfg: Config, folder: Path, against: Sequence[str]) -> str:
    """Raises:
        FileNotFoundError: When the folder has no run.json.
        EvalSetError: When its questions.yaml cannot be read.
    """
    run = json.loads((folder / "run.json").read_text(encoding="utf-8"))
    questions = load_questions(folder / QUESTIONS_COPY)
    by_id = {q.id: q for q in questions}
    answers = [pqa_answer(folder, by_id[r["id"]], r) for r in run.get("questions", []) if r["id"] in by_id]
    ask, built = ask_side(cfg, against)
    index = read_index_record(cfg) or {}
    if index.get("index_name") != run.get("index_name"):
        index = {"corpus_built_at": run.get("index_corpus_built_at"), "papers_indexed": "unknown"}
    fb = run.get("fallback") or {}
    lines = [f"# PaperQA2 benchmark {run.get('name')}", "",
             f"PaperQA2 {run.get('versions', {}).get('paper-qa')}, LiteLLM {run.get('versions', {}).get('litellm')}; "
             f"models {run.get('models')}, effort {run.get('effort')}; re-run on "
             f"{(fb.get('models') or {}).get('answer', 'none')}. Index {run.get('index_name')}, corpus built "
             f"{run.get('index_corpus_built_at')}. Started {run.get('started')}, ended {run.get('ended')}"
             + (f"; stopped: {run['stopped']}" if run.get("stopped") else "") + ".",
             "Code checks only: outcomes, papers cited, must-cite keys, em dashes, cost. Facts and pass or fail "
             "are graded by hand, for both tools against the same keys.", "",
             "## Per question", ""] + _per_question(answers)
    if run.get("reruns_not_run"):
        lines += ["", f"Re-runs not run: {run['reruns_not_run']['command']}"]
    lines += ["", "## Corpus difference", ""] + _corpus_difference(cfg, index, built, questions, ask)
    lines += ["", f"## Side by side with {', '.join(against)}", ""] + _side_by_side(answers, ask)
    lines += ["", "## Totals", ""] + _totals(cfg, run, answers)
    return "\n".join(lines) + "\n"


def report_command(cfg: Config, name: str, against: str, out: TextIO) -> int:
    folder = run_dir(cfg, name)
    names = [n for n in against.replace(" ", "").split(",") if n]
    try:
        text = report_text(cfg, folder, names)
    except FileNotFoundError:
        alert(f"{folder} has no run.json: no PaperQA2 run named {name}", out)
        return 1
    except EvalSetError as exc:
        alert(str(exc), out)
        return 1
    (folder / REPORT_FILE).write_text(text, encoding="utf-8")
    totals = text.split("## Totals\n", 1)[-1].strip()
    say(f"PaperQA2 benchmark {name}\n{totals}\nReport: {folder / REPORT_FILE}", out)
    return 0
