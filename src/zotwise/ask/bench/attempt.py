"""One attempt at one question: the job, the runner, and what its result means.

An attempt is a whole question on one model choice for every role. Its outcome:
- `ok`: an answer, and fewer than one in four evidence summaries refused;
- `lost evidence`: an answer, but at least one in four summary calls refused (a quarter of the evidence gone
  changes the answer), so the question is asked again on the fallback model;
- `refused`: the agent or the answer call was refused;
- `stopped: cap`: the next request would have passed the run's cap, so it was not sent;
- `failed`: the runner ended without an answer.
Every call is priced again here with zotwise's own table, from the usage the runner recorded.
"""

import json
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ...discovery.triage import prices
from ...discovery.triage.apikey import KeyFailure, REJECTED
from .common import ModelChoice, Runner, base_job, model_job, read_result, start_runner

OK, LOST, REFUSED, STOPPED, FAILED = "ok", "lost evidence", "refused", "stopped: cap", "failed"
LOST_SHARE = 0.25
# Errors that mean the key itself was turned away: the run stops at once, with no retry.
KEY_ERRORS = ("AuthenticationError", "PermissionDeniedError")


@dataclass
class Attempt:
    qid: int
    choice: ModelChoice
    suffix: str                                   # "" for the main attempt, ".opus5" and so on for a re-run
    outcome: str = FAILED
    reason: Optional[str] = None
    usd: float = 0.0
    calls: int = 0
    summary_calls: int = 0
    summary_refusals: int = 0
    refusal_category: Optional[str] = None
    seconds: float = 0.0
    answer: str = ""
    sent: Dict[str, Dict[str, Any]] = field(default_factory=dict)   # role -> effort and sampling as posted
    versions: Dict[str, str] = field(default_factory=dict)

    @property
    def answered(self) -> bool:
        return self.outcome in (OK, LOST)

    def record(self) -> Dict[str, Any]:
        return {"model": self.choice.label(), "file": f"{self.qid}{self.suffix}.md" if self.answered else None,
                "outcome": self.outcome, "reason": self.reason, "usd": round(self.usd, 6), "calls": self.calls,
                "summary_refusals": f"{self.summary_refusals} of {self.summary_calls}",
                "refusal_category": self.refusal_category, "seconds": self.seconds, "sent": self.sent}


def suffix_for(model: str) -> str:
    """`claude-opus-5` -> `.opus5`: the re-run's files sit beside the first attempt's."""
    return "." + model.removeprefix("claude-").replace("-", "")


def priced(calls: List[Dict[str, Any]]) -> float:
    """The attempt's cost from its calls' usage, at full list price."""
    return sum(prices.cost(c["model"], c.get("usage") or {}, batch=False) for c in calls if c.get("usage"))


class KeyRejected(KeyFailure):
    """A key turned away part way through an attempt, with what its earlier calls cost: they were paid for,
    so the run's spend and the ledger count them."""

    def __init__(self, message: str, usd: float) -> None:
        super().__init__(message)
        self.usd = usd


def judge(a: Attempt, result: Dict[str, Any]) -> Attempt:
    """Fills the attempt from the runner's result.

    Raises:
        KeyRejected: When any call was turned away for the key.
    """
    calls: List[Dict[str, Any]] = list(result.get("calls") or [])
    # Priced before the key check, so a rejected attempt still carries what it spent.
    a.calls, a.usd, a.seconds = len(calls), priced(calls), float(result.get("seconds") or 0)
    if any(any(k in str(c.get("error") or "") for k in KEY_ERRORS) for c in calls):
        raise KeyRejected(REJECTED, a.usd)
    a.versions = dict(result.get("versions") or {})
    for c in calls:
        if c.get("sent") and c.get("role") not in a.sent:
            a.sent[str(c.get("role"))] = c["sent"]
    summaries = [c for c in calls if c.get("role") == "summary"]
    a.summary_calls, a.summary_refusals = len(summaries), sum(1 for c in summaries if c.get("refused"))
    main_refused = [c for c in calls if c.get("role") in ("agent", "answer") and c.get("refused")]
    a.answer = str(result.get("answer") or "")
    stopped = str(result.get("stopped") or "")
    if stopped.startswith("cap"):
        a.outcome, a.reason = STOPPED, stopped
    elif main_refused:
        a.outcome = REFUSED
        a.refusal_category = str(main_refused[0].get("finish_reason") or main_refused[0].get("error") or "")
        a.reason = f"{main_refused[0].get('role')} call refused ({a.refusal_category})"
    elif stopped:
        a.outcome, a.reason = FAILED, stopped
    elif result.get("status") == "error" or not a.answer.strip():
        a.outcome, a.reason = FAILED, str(result.get("error") or "no answer")
    elif a.summary_calls and a.summary_refusals >= LOST_SHARE * a.summary_calls:
        a.outcome = LOST
        a.reason = f"{a.summary_refusals} of {a.summary_calls} evidence summaries refused"
    else:
        a.outcome = OK
    return a


def ask(cfg: Any, folder: Path, qid: int, question: str, choice: ModelChoice, suffix: str, usd_limit: float,
        index_name: str, embedding: Path, env: Dict[str, str], run: Optional[Runner] = None) -> Attempt:
    """Runs one attempt and writes `<id><suffix>.json` (the whole session as the runner gave it, with the
    calls priced again here) and, when it answered, `<id><suffix>.md` (the answer as PaperQA2 formats it,
    with its references). The key is in `env` only, never in the job file."""
    a = Attempt(qid, choice, suffix)
    with tempfile.TemporaryDirectory(prefix="zotwise-pqa-") as tmp:
        out = Path(tmp) / "result.json"
        job = {**base_job(cfg, "ask", out, index_name, embedding), **model_job(choice),
               "usd_limit": round(usd_limit, 6), "question": question}
        code = start_runner(cfg, job, Path(tmp) / "job.json", env, **({"run": run} if run else {}))
        result = read_result(out)
    if not result:
        a.reason = f"the runner ended with exit {code} and no result"
        _write(folder, a, {"question": question, "error": a.reason})
        return a
    judge(a, result)
    _write(folder, a, {**result, "priced_usd": round(a.usd, 6), "outcome": a.outcome, "reason": a.reason})
    if a.answered:
        text = str(result.get("formatted_answer") or a.answer)
        (folder / f"{qid}{suffix}.md").write_text(text if text.endswith("\n") else text + "\n", encoding="utf-8")
    return a


def _write(folder: Path, a: Attempt, body: Dict[str, Any]) -> None:
    (folder / f"{a.qid}{a.suffix}.json").write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n",
                                                    encoding="utf-8")
