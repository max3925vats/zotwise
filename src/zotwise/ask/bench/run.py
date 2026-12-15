"""`zotwise ask bench paperqa run --name N`: the evaluation questions to PaperQA2, on the API key, priced.

The run takes no lock: it reads only its own index and the questions file, so ingest or the weekly run cannot
disturb it; it refuses an index that is missing or was built under other settings. Every selected question is
asked once on the main models first, then the ones refused (or with a quarter of their evidence refused) are
asked again, whole, on the fallback model, so a cap stop never costs a main answer. Question 19 follows 6:
PaperQA2 has no conversation, so 6's graded answer is sent with it, and it waits until 6 is settled. Questions
17 and 18 need data PaperQA2 cannot have and are never asked. Outputs go to `data/ask_eval/<name>/`, an existing
name refused; the API key goes to the runner's environment only.
"""

import json
import shlex
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, TextIO

from ...config import Config
from ...console import alert, item, say
from ...discovery.triage import apikey
from ...exit_codes import EXIT_LIMIT, EXIT_OK, EXIT_UNREACHABLE
from ...ingest.extract import utc_iso
from ..eval_run import _NAME, run_dir
from ..eval_set import EvalSetError, Question, load_questions, parse_only, run_order, select
from ..eval_store import QUESTIONS_COPY
from .attempt import LOST, OK, REFUSED, STOPPED, Attempt, KeyRejected, ask, suffix_for
from .common import (ANSWER_SETTINGS, EFFORT, EFFORTS, FALLBACK, INDEX_SETTINGS, MODEL, BenchError, ModelChoice,
                     Runner, check_model, embedding_snapshot, parse_choice, runner_env, settings_hash)
from .index import read_index_record
from .ledger import Spend, append_ledger, ledger_path, ledger_total, run_cap, target_line

TOOL = "paperqa2"
LEFT_OUT = {17: "left out: needs data PaperQA2 does not have", 18: "left out: needs data PaperQA2 does not have"}
SKIPPED, NOT_RUN = "skipped", "not run"


@dataclass(frozen=True)
class Options:
    name: str
    only: Optional[str] = None
    model: Optional[str] = None
    summary_model: Optional[str] = None
    effort: Optional[str] = None
    fallback: Optional[str] = None
    questions_file: Optional[Path] = None
    usd_total: Optional[float] = None
    dry_run: bool = False


@dataclass
class Plan:
    questions_file: Path
    questions: List[Question]
    added: List[int]
    main: ModelChoice
    fallback: Optional[ModelChoice]
    cap: float


def plan(cfg: Config, opts: Options) -> Plan:
    """The questions and models of the run.

    Raises:
        EvalSetError: A bad name, questions file or `--only`.
        BenchError: `--only` names 17 or 18, or a model or effort is unknown.
    """
    if not _NAME.match(opts.name):
        raise EvalSetError(f"--name {opts.name!r}: use letters, digits, dot, dash and underscore")
    qfile = opts.questions_file or cfg.ask_eval_file
    if qfile is None:
        raise EvalSetError("no questions file: set ask_eval_file in config.toml or pass --questions-file")
    only = parse_only(opts.only)
    named = sorted(set(only or []) & set(LEFT_OUT))
    if named:
        raise BenchError(f"--only {', '.join(map(str, named))}: {LEFT_OUT[named[0]]}")
    chosen, added = select([q for q in load_questions(qfile) if q.id not in LEFT_OUT], only)
    model = opts.model or MODEL
    effort = opts.effort or EFFORT
    if effort not in EFFORTS:
        raise BenchError(f"--effort {effort!r}: use one of {', '.join(EFFORTS)}")
    main = ModelChoice(model, opts.summary_model or model, effort)
    for m in set(main.models().values()):
        check_model(m)
    text = opts.fallback or FALLBACK
    fallback = None if text == "none" else parse_choice(text)
    return Plan(qfile, chosen, added, main, fallback, run_cap(cfg, opts.usd_total))


def check_index(cfg: Config) -> Dict[str, Any]:
    """The index record, when there is one built under today's settings.

    Raises:
        BenchError: When it is missing or its settings hash differs.
    """
    rec = read_index_record(cfg)
    if rec is None:
        raise BenchError("no PaperQA2 index: run `zotwise ask bench paperqa index` first")
    if rec.get("settings_hash") != settings_hash():
        raise BenchError("the PaperQA2 index was built under other settings (its settings hash differs): "
                         "run `zotwise ask bench paperqa index` again")
    return rec


def follow_up_text(q: Question, earlier: Question, earlier_answer: str) -> str:
    """A follow-up as one question: PaperQA2 keeps no conversation, so the earlier question and its answer come
    with it."""
    return f"Earlier question: {earlier.question}\n\nEarlier answer: {earlier_answer}\n\nFollow-up: {q.question}"


def rerun_command(name: str, ids: List[int], fb: ModelChoice) -> str:
    return shlex.join(["zotwise", "ask", "bench", "paperqa", "run", "--name", f"{name}-rerun", "--only",
                       ",".join(map(str, ids)), "--model", fb.model, "--summary-model", fb.summary_model,
                       "--effort", fb.effort, "--fallback-model", "none"])


@dataclass
class Book:
    """What the run has done so far, question by question."""

    attempts: Dict[int, List[Attempt]] = field(default_factory=dict)
    skipped: Dict[int, str] = field(default_factory=dict)
    not_fit: List[int] = field(default_factory=list)
    stopped: Optional[str] = None

    def graded(self, qid: int) -> Optional[Attempt]:
        """The answer that is graded: the main one when it answered with its evidence; the re-run's when the main
        was refused; for lost evidence the re-run's when it answered cleanly, else the main one (both are shown
        in the report)."""
        tries = self.attempts.get(qid) or []
        main, rerun = (tries + [None, None])[:2]
        if main is None:
            return None
        if main.outcome == OK:
            return main
        if main.outcome == LOST:
            return rerun if rerun is not None and rerun.outcome == OK else main
        return rerun if rerun is not None and rerun.answered else None


def run_bench(cfg: Config, opts: Options, out: TextIO, run: Optional[Runner] = None,
              key: Callable[[], str] = apikey.keychain_key, today: Callable[[], date] = date.today) -> int:
    try:
        p = plan(cfg, opts)
    except (EvalSetError, BenchError) as exc:
        alert(str(exc), out)
        return 1
    if opts.dry_run:
        return dry_run(cfg, opts, p, out)
    target = run_dir(cfg, opts.name)
    if target.exists():
        alert(f"{target} exists: a run is never overwritten; choose another --name", out)
        return 1
    try:
        rec = check_index(cfg)
        embedding = embedding_snapshot()
        if embedding is None:
            raise BenchError("the bge-base embedding model is not in the Hugging Face cache")
        apikey.check_not_expired(cfg.anthropic_key_expires, today())
        env = runner_env(key())
    except BenchError as exc:
        alert(str(exc), out)
        return 1
    except apikey.KeyFailure as exc:
        # A key missing or expired before the run is the same stop as one the API rejects during it.
        alert(str(exc), out)
        return EXIT_UNREACHABLE
    if (warn := apikey.expiry_warning(cfg.anthropic_key_expires, today())) is not None:
        alert(warn, out)
    target.mkdir(parents=True)
    (target / QUESTIONS_COPY).write_bytes(p.questions_file.read_bytes())
    spend = Spend(cap=p.cap, before=ledger_total(ledger_path(cfg)))
    meta = _meta(opts, p, rec)
    say(f"PaperQA2 run {opts.name}: {len(p.questions)} questions on {p.main.label()}; re-run of a refused "
        f"question on {p.fallback.label() if p.fallback else 'none'}; cap ${p.cap:.2f} this run", out)
    say(target_line(spend.before), out)
    book = Book()
    key_failed = False
    try:
        _ask_all(cfg, opts, p, rec, embedding, env, run, target, spend, book, meta, out)
    except apikey.KeyFailure as exc:
        book.stopped, key_failed = str(exc), True
        alert(str(exc), out)
    finally:
        meta["ended"] = utc_iso()
        _save(target, meta, p, book, spend)
        append_ledger(ledger_path(cfg), opts.name, spend.spent, sum(a.calls for t in book.attempts.values()
                                                                    for a in t), meta["started"], meta["ended"])
    _end_lines(opts, p, book, spend, out)
    if not book.stopped:
        return EXIT_OK
    # A key the API refuses is a login stop (2); every other stop is the dollar cap, which exits as a usage cap.
    return EXIT_UNREACHABLE if key_failed else EXIT_LIMIT


def _ask_all(cfg: Config, opts: Options, p: Plan, rec: Dict[str, Any], embedding: Path, env: Dict[str, str],
             run: Optional[Runner], target: Path, spend: Spend, book: Book, meta: Dict[str, Any],
             out: TextIO) -> None:
    by_id = {q.id: q for q in p.questions}
    firsts, after = run_order(p.questions)
    pending: List[int] = []

    def attempt(q: Question, choice: ModelChoice, suffix: str) -> Optional[Attempt]:
        if book.stopped:
            return None
        if not spend.fits_question():
            book.stopped = (f"cap: ${spend.spent:.2f} spent, and a question may need up to $3.00 of the "
                            f"${p.cap:.2f} cap")
            return None
        text = q.question
        if q.follows is not None:
            parent = book.graded(q.follows)
            text = follow_up_text(q, by_id[q.follows], parent.answer if parent else "")
        try:
            a = ask(cfg, target, q.id, text, choice, suffix, spend.left(), str(rec["index_name"]), embedding, env,
                    run)
        except KeyRejected as exc:
            spend.add(exc.usd)
            raise
        book.attempts.setdefault(q.id, []).append(a)
        if (over := spend.add(a.usd)) is not None:
            say(over, out)
        if a.outcome == STOPPED:
            book.stopped = a.reason or STOPPED
        item(f"Q{q.id} on {choice.model}: {a.outcome}" + (f" ({a.reason})" if a.reason and a.outcome != OK else "")
             + f"; ${a.usd:.2f}, {a.calls} calls, summaries refused {a.summary_refusals} of {a.summary_calls}",
             out, problem=a.outcome != OK)
        _save(target, meta, p, book, spend)
        return a

    def settle(q: Question) -> None:
        """After a question's last attempt: its follow-ups run now if it has a graded answer."""
        for f in after.get(q.id, []):
            if book.graded(q.id) is None:
                book.skipped[f.id] = f"follows {q.id}, which has no answer"
                continue
            a = attempt(f, p.main, "")
            if a is not None and a.outcome in (REFUSED, LOST) and p.fallback is not None:
                pending.append(f.id)
            elif a is not None:
                settle(f)

    for q in firsts:
        a = attempt(q, p.main, "")
        if a is not None and a.outcome in (REFUSED, LOST) and p.fallback is not None:
            pending.append(q.id)
        elif a is not None:
            settle(q)
    while pending:
        qid = pending.pop(0)
        q = by_id[qid]
        if book.stopped or p.fallback is None or not spend.fits_question():
            book.not_fit.append(qid)
            continue
        attempt(q, p.fallback, suffix_for(p.fallback.model))
        settle(q)


def _meta(opts: Options, p: Plan, rec: Dict[str, Any]) -> Dict[str, Any]:
    return {"name": opts.name, "tool": TOOL, "route": "messages_api", "questions_file": str(p.questions_file),
            "versions": rec.get("versions") or {}, "settings": {**ANSWER_SETTINGS, **INDEX_SETTINGS},
            "index_name": rec.get("index_name"), "index_corpus_built_at": rec.get("corpus_built_at"),
            "models": p.main.models(), "effort": p.main.effort,
            "fallback": {"models": p.fallback.models(), "effort": p.fallback.effort} if p.fallback else None,
            "only": opts.only, "added_for_follow_ups": p.added, "cap_usd": p.cap,
            "left_out": {str(k): v for k, v in LEFT_OUT.items()}, "started": utc_iso(), "ended": None}


def _record(q: Question, book: Book, p: Plan) -> Dict[str, Any]:
    tries = book.attempts.get(q.id) or []
    graded = book.graded(q.id)
    if not tries:
        outcome = SKIPPED if q.id in book.skipped else NOT_RUN
        return {"id": q.id, "outcome": outcome, "reason": book.skipped.get(q.id) or book.stopped, "graded": None,
                "attempts": []}
    main = tries[0]
    outcome = main.outcome
    if len(tries) > 1:
        outcome = (f"{main.outcome}; re-run {tries[1].outcome}" if not (main.outcome == REFUSED and
                                                                       tries[1].outcome == REFUSED)
                   else "refused on both")
    both = main.outcome == LOST and len(tries) > 1 and tries[1].answered
    return {"id": q.id, "outcome": outcome, "reason": main.reason, "attempts": [a.record() for a in tries],
            "graded": None if graded is None else graded.choice.model, "both_shown": both,
            "graded_file": None if graded is None else f"{q.id}{graded.suffix}.md",
            "rerun_not_run": q.id in book.not_fit}


def _save(target: Path, meta: Dict[str, Any], p: Plan, book: Book, spend: Spend) -> None:
    tries = [a for t in book.attempts.values() for a in t]
    effort_sent: Dict[str, Any] = {}
    for a in tries:
        for role, sent in a.sent.items():
            effort_sent.setdefault(f"{a.choice.model} {role}", sent)
    reruns = [a for a in tries if a.suffix]
    body = {**meta, "stopped": book.stopped, "effort_as_sent": effort_sent,
            "versions": next((a.versions for a in tries if a.versions), meta["versions"]),
            "questions": [_record(q, book, p) for q in p.questions],
            "reruns_not_run": ({"ids": book.not_fit, "command": rerun_command(meta["name"], book.not_fit, p.fallback)}
                               if book.not_fit and p.fallback else None),
            "totals": {"usd": round(spend.spent, 6), "main_usd": round(sum(a.usd for a in tries if not a.suffix), 6),
                       "rerun_usd": round(sum(a.usd for a in reruns), 6), "calls": sum(a.calls for a in tries),
                       "ledger_before_usd": round(spend.before, 6)}}
    tmp = target / "run.json.tmp"
    tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(target / "run.json")


def _end_lines(opts: Options, p: Plan, book: Book, spend: Spend, out: TextIO) -> None:
    counts: Dict[str, int] = {}
    for q in p.questions:
        a = book.graded(q.id)
        key = (f"answered on {a.choice.model}" if a is not None else
               SKIPPED if q.id in book.skipped else NOT_RUN if q.id not in book.attempts
               else "refused on both" if len(book.attempts[q.id]) > 1 else book.attempts[q.id][0].outcome)
        counts[key] = counts.get(key, 0) + 1
    say(f"PaperQA2 run {opts.name}: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        + (f"; stopped: {book.stopped}" if book.stopped else ""), out)
    reruns = sum(a.usd for t in book.attempts.values() for a in t if a.suffix)
    say(f"Cost this run ${spend.spent:.2f} (re-runs ${reruns:.2f}) of the ${p.cap:.2f} cap", out)
    say(target_line(spend.before + spend.spent), out)
    if book.not_fit and p.fallback is not None:
        say(f"Re-runs not run in this run ({', '.join(map(str, book.not_fit))}): "
            + rerun_command(opts.name, book.not_fit, p.fallback), out)


def dry_run(cfg: Config, opts: Options, p: Plan, out: TextIO) -> int:
    say(f"DRY RUN: PaperQA2 run {opts.name}; nothing started, the Keychain not read.", out)
    say(f"Questions {p.questions_file}: {len(p.questions)} to ask"
        + (f" (added for their follow-ups: {', '.join(map(str, p.added))})" if p.added else "")
        + "; 17 and 18 left out (need data PaperQA2 does not have)", out)
    say(f"Models: {p.main.label()}; re-run of a refused question: {p.fallback.label() if p.fallback else 'none'}",
        out)
    say(f"Settings: {json.dumps(ANSWER_SETTINGS, sort_keys=True)}; other PaperQA2 settings its own", out)
    say(f"Cap this run ${p.cap:.2f} (a question starts only with $3.00 of it left); "
        + target_line(ledger_total(ledger_path(cfg))), out)
    firsts, after = run_order(p.questions)
    later = [f for q in firsts for f in after.get(q.id, [])]
    say("Order: " + " ".join(f"Q{q.id}" for q in firsts)
        + ("; " + ", ".join(f"Q{f.id} after Q{f.follows} is settled, with its answer" for f in later)
           if later else "") + "; then the re-runs of refused questions", out)
    try:
        rec = check_index(cfg)
        say(f"Index {rec.get('index_name')}: {rec.get('papers_indexed')} papers, corpus built "
            f"{rec.get('corpus_built_at')}", out)
    except BenchError as exc:
        say(f"Index: {exc} (a real run would refuse)", out)
    if run_dir(cfg, opts.name).exists():
        say(f"{run_dir(cfg, opts.name)} exists: a real run under this name would be refused", out)
    return 0
