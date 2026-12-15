"""Stream fixtures and a fake `claude` for the ask eval tests: no test starts a model.

`Script` builds one session's `stream-json` lines; `FakeClaude` plays the script for each question (picked by
the question text) into the transcript, records every argv and folder, and returns the exit code.
"""

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from zotwise.ask.common import cite, cites
from zotwise.config import Config

MODEL = "claude-opus-5-5"
EM = "—"


def cite_of(cfg: Config, key: str, label: Optional[str] = None) -> str:
    """The cite string the tools return for an ask_fakes paper, built by the tools' own rule from the corpus
    (first author's surname and year, the paper's note path). `label` stands in for a cite the answer got wrong
    or invented, at the same paper's link."""
    with closing(sqlite3.connect(cfg.corpus_db_path)) as conn:
        conn.row_factory = sqlite3.Row
        if label is None:
            return cites(conn, cfg.vault_root, [key])[key]
        (note_path,) = conn.execute("SELECT note_path FROM papers WHERE item_key = ?", (key,)).fetchone()
    return cite(cfg.vault_root, label, note_path)


@dataclass
class Script:
    session: str = "sess-1"
    lines: List[Dict[str, Any]] = field(default_factory=list)
    exit_code: int = 0
    _n: int = 0

    def __post_init__(self) -> None:
        self.lines.append({"type": "system", "subtype": "init", "session_id": self.session,
                           "tools": ["Skill", "mcp__zotwise__paper"], "mcp_servers": [{"name": "zotwise"}]})

    def _id(self) -> str:
        self._n += 1
        return f"toolu_{self.session}_{self._n}"

    def call(self, name: str, given: Dict[str, Any], result: Any) -> "Script":
        tid = self._id()
        self.lines.append({"type": "assistant", "session_id": self.session, "message": {
            "model": MODEL, "content": [{"type": "tool_use", "id": tid, "name": name, "input": given}]}})
        text = result if isinstance(result, str) else json.dumps(result)
        self.lines.append({"type": "user", "session_id": self.session, "message": {
            "content": [{"type": "tool_result", "tool_use_id": tid, "content": [{"type": "text", "text": text}]}]}})
        return self

    def skill(self) -> "Script":
        return self.call("Skill", {"skill": "ask-library"}, "Launching skill: ask-library")

    def tool(self, name: str, given: Dict[str, Any], result: Any) -> "Script":
        return self.call(f"mcp__zotwise__{name}", given, result)

    def answer(self, text: str) -> "Script":
        self.lines.append({"type": "assistant", "session_id": self.session,
                           "message": {"model": MODEL, "content": [{"type": "text", "text": text}]}})
        self.lines.append({"type": "result", "subtype": "success", "is_error": False, "result": text,
                           "session_id": self.session, "num_turns": 4, "total_cost_usd": 0.5,
                           "usage": {"input_tokens": 100, "output_tokens": 50, "cache_read_input_tokens": 10,
                                     "cache_creation_input_tokens": 5}})
        return self

    def refused(self) -> "Script":
        self.lines.append({"type": "user", "message": {"content": [{"type": "text", "text":
                           "Your response above was stopped by a safety classifier."}]}})
        self.lines.append({"type": "result", "subtype": "error_during_execution", "is_error": True, "result": ""})
        self.exit_code = 1
        return self

    def timed_out(self) -> "Script":
        self.lines.append({"type": "zotwise_timeout", "minutes": 45})
        self.exit_code = 124
        return self

    def usage_limit(self) -> "Script":
        self.lines.append({"type": "rate_limit_event", "rate_limit_info": {
            "status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1900000000}})
        self.lines.append({"type": "result", "subtype": "error_during_execution", "is_error": True,
                           "result": "You've hit your limit"})
        self.exit_code = 1
        return self

    def text(self) -> str:
        return "\n".join(json.dumps(x) for x in self.lines) + "\n"


class FakeClaude:
    """An Extractor: plays the script whose key the question starts with; records (argv, folder)."""

    def __init__(self, scripts: Dict[str, Script]) -> None:
        self.scripts = scripts
        self.calls: List[Tuple[List[str], Path]] = []

    def __call__(self, argv: List[str], cwd: Path, log: Path) -> int:
        self.calls.append((list(argv), cwd))
        assert (cwd / ".claude" / "skills" / "ask-library" / "SKILL.md").is_file()
        question = argv[2]
        script = next(s for k, s in self.scripts.items() if question.startswith(k))
        log.write_text(script.text(), encoding="utf-8")
        return script.exit_code

    def question_order(self) -> List[str]:
        return [argv[2] for argv, _ in self.calls]


def questions_yaml(path: Path, body: str) -> Path:
    path.write_text("version: 1\nquestions:\n" + body, encoding="utf-8")
    return path


def skill_folder(root: Path) -> Path:
    folder = root / "ask-library"
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text("---\nname: ask-library\ndescription: test\n---\n# ask-library\n")
    return folder
