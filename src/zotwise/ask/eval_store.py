"""The files of one ask eval run in `data/ask_eval/<name>/`.

Per question `<id>.jsonl` (the stream, written by the session itself) and `<id>.md` (the final answer as shown);
for the run `run.json` (settings, corpus build, per question outcome, tool calls and tokens), `questions.yaml`
(the questions file as asked, so the report reads the set this run used) and `report.md`. `run.json` is
rewritten after every question, so a run that dies keeps what it finished.
"""

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List

from .eval_session import Answer
from .eval_stream import read_stream

RUN_FILE = "run.json"
QUESTIONS_COPY = "questions.yaml"
REPORT_FILE = "report.md"


@dataclass
class RunFiles:
    folder: Path
    meta: Dict[str, Any]
    _order: List[int] = field(default_factory=list)

    def answer(self, qid: int, a: Answer, extractor_log: Path) -> None:
        """`<id>.md`: the answer as the session gave it, when it gave one."""
        text = extractor_log.read_text(encoding="utf-8", errors="replace") if extractor_log.exists() else ""
        reply = read_stream(text).answer
        if reply is not None and reply.strip():
            (self.folder / f"{qid}.md").write_text(reply if reply.endswith("\n") else reply + "\n", encoding="utf-8")

    def save(self, answers: Dict[int, Answer]) -> None:
        for qid in answers:
            if qid not in self._order:
                self._order.append(qid)
        body = {**self.meta, "questions": [answers[i].record() for i in self._order]}
        tmp = self.folder / (RUN_FILE + ".tmp")
        tmp.write_text(json.dumps(body, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
        tmp.replace(self.folder / RUN_FILE)


def read_run(folder: Path) -> Dict[str, Any]:
    """run.json of a run folder.

    Raises:
        FileNotFoundError: When the folder has no run.json.
    """
    data: Dict[str, Any] = json.loads((folder / RUN_FILE).read_text(encoding="utf-8"))
    return data
