"""Fakes for the PaperQA2 benchmark tests: a library with a current index record, and a runner subprocess that
answers from a script instead of starting PaperQA2."""

import json
import subprocess
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from ask_eval_fakes import questions_yaml
from ask_fakes import build
from zotwise.ask.bench import common
from zotwise.config import Config

KEY = "fake-api-key-never-written"
QUESTIONS = """\
  - id: 1
    type: value
    question: "Q-one: what binds?"
    must_cite: [[AAAA1111]]
  - id: 2
    type: lineage
    question: "Q-two: how did it develop?"
    must_cite: [[BBBB2222, CCCC3333]]
    should_cite: [AAAA1111]
  - id: 6
    type: synthesis
    question: "Q-six: compare them"
  - id: 13
    type: value
    question: "Q-thirteen: a risky one"
  - id: 17
    type: value
    question: "Q-seventeen: needs the vault"
  - id: 18
    type: value
    question: "Q-eighteen: needs the vault"
  - id: 19
    type: follow_up
    follows: 6
    question: "Q-nineteen: and then?"
"""


def library(tmp_path: Path, monkeypatch: Any, cap: float = 25.0) -> Config:
    """The fake library with an index record built under today's settings, the embedding model present, and an
    OpenAI key in the environment that must never reach the runner."""
    cfg = replace(build(tmp_path), ask_eval_file=questions_yaml(tmp_path / "q.yaml", QUESTIONS),
                  api_usd_cap_per_run=cap)
    home = common.home(cfg)
    home.mkdir(parents=True)
    (home / "index.json").write_text(json.dumps({
        "index_name": "pqa_test", "settings_hash": common.settings_hash(), "corpus_built_at": "2026-11-30T21:26:53",
        "papers_indexed": 3, "versions": {"paper-qa": "2026.8.12", "litellm": "1.84.1"}}))
    model = tmp_path / "hf" / "bge"
    model.mkdir(parents=True)
    monkeypatch.setattr("zotwise.ask.bench.run.embedding_snapshot", lambda: model)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-should-not-pass")
    return cfg


def call(role: str, model: str, refused: bool = False, inp: int = 10000, out: int = 1000,
         error: Optional[str] = None) -> Dict[str, Any]:
    sent = ({"output_config": {"effort": "high"}} if role == "agent"
            else {"thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}})
    return {"role": role, "model": model, "usage": {} if error else {"input_tokens": inp, "output_tokens": out},
            "finish_reason": "content_filter" if refused else "stop", "refused": refused, "error": error,
            "sent": {"model": model, **sent}}


def session(model: str, answer: str = "", summaries: int = 8, summary_refused: int = 0,
            refuse: Optional[str] = None, contexts: Sequence[Tuple[str, str, bool]] = (),
            stopped: Optional[str] = None, extra_calls: Sequence[Dict[str, Any]] = ()) -> Dict[str, Any]:
    """A runner result: four agent calls, the summaries (some refused), one answer call. `refuse` names the role
    whose call is refused ("agent" or "answer")."""
    calls = [call("agent", model, refused=refuse == "agent" and i == 0) for i in range(4)]
    calls += [call("summary", model, refused=i < summary_refused) for i in range(summaries)]
    calls += [call("answer", model, refused=refuse == "answer")] + list(extra_calls)
    text = "" if refuse else answer
    return {"status": "success", "answer": text,
            "formatted_answer": f"Question: q\n\n{text}\n\nReferences\n\n1. (AAAA1111 pages 1-2): Smith 2019" if text
            else "", "references": "", "stopped": stopped, "seconds": 12.0,
            "contexts": [{"name": f"{k} pages {p}", "item_key": k, "score": 8, "summary": "s", "used": u}
                         for k, p, u in contexts],
            "tool_calls": [{"tool": "paper_search", "arguments": "{}"}], "calls": calls,
            "versions": {"paper-qa": "2026.8.12", "litellm": "1.84.1"}}


Script = Callable[[str, str], Dict[str, Any]]


class FakeRunner:
    """`uv run ... python -m pqa_bench job.json`, answering each job from `script(question, model)`."""

    def __init__(self, script: Script) -> None:
        self.script = script
        self.calls: List[Dict[str, Any]] = []

    def __call__(self, argv: List[str], cwd: str, env: Dict[str, str], check: bool) -> Any:
        job = json.loads(Path(argv[-1]).read_text())
        self.calls.append({"job": job, "env": dict(env), "job_text": Path(argv[-1]).read_text()})
        Path(job["out"]).write_text(json.dumps(self.script(job["question"], job["models"]["answer"])))
        return subprocess.CompletedProcess(argv, 0)

    def asked(self) -> List[Tuple[str, str]]:
        """(first word of the question, model) in the order asked."""
        return [(c["job"]["question"].split(":")[0], c["job"]["models"]["answer"]) for c in self.calls]


def answering(text: str = "It binds (AAAA1111 pages 1-2).") -> Script:
    return lambda q, m: session(m, answer=f"{text} [{q.split(':')[0]}]", contexts=[("AAAA1111", "1-2", True)])
