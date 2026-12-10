"""One ask eval session: one question, asked headless as the Claude app would ask it.

The session runs in a folder of its own holding a copy of the skill (so it is picked by its description, as in
the app; the question carries no slash command) and an MCP config naming one server, `zotwise`, started as
`uv run --directory <repo> zotwise mcp`. Its tools are the Skill tool and the ten read tools; `save_answer` is
denied by name, so the eval writes nothing to the vault. A follow-up resumes its first question's session in
that question's folder. The one call that starts a model is the `Extractor` passed in; tests pass a fake.
"""

import json
import shutil
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..config import REPO_ROOT
from ..ingest.extract import Extractor
from ..ingest.skill import ISOLATION, install_skill
from ..ingest.tools import transcript_warning
from ..ingest.transcript import AUTH_FAILED, read_transcript, setup_warning
from .eval_stream import MCP_PREFIX, SKILL_NAME, read_stream

READ_TOOLS = ("schema", "sql", "search", "paper", "concept", "related", "citing_lineage", "outside_citations",
              "unextracted", "pdf_pages")
ALLOWED = ("Skill", *(MCP_PREFIX + t for t in READ_TOOLS))
DENIED = (MCP_PREFIX + "save_answer",)
MCP_FILE = "mcp.json"
SERVER = "zotwise"
QUESTION_SHOWN = 60     # characters of the question a dry run prints

OK, FAILED, REFUSED, TIMED_OUT, USAGE_LIMIT, AUTH = "ok", "failed", "refused", "timed_out", "usage_limit", AUTH_FAILED
SKIPPED, NOT_RUN = "skipped", "not_run"


def mcp_config(uv: Optional[str] = None, repo: Path = REPO_ROOT) -> Dict[str, Any]:
    """The session's one MCP server, as `zotwise mcp --print-config` gives it."""
    return {"mcpServers": {SERVER: {"command": uv or shutil.which("uv") or "uv",
                                    "args": ["run", "--directory", str(repo), "zotwise", "mcp"]}}}


def build_command(question: str, model: str, effort: str, mcp_file: Path,
                  resume: Optional[str] = None) -> List[str]:
    """argv for one question. The question goes as written. `--tools Skill` leaves no other built-in tool;
    `--allowedTools` pre-approves the Skill tool and the ten read tools (a headless session gets no approval for
    anything else); `--disallowedTools` removes `save_answer`."""
    argv = ["claude", "-p", question, "--model", model, "--effort", effort]
    if resume is not None:
        argv += ["--resume", resume]
    return [*argv, *ISOLATION, "--mcp-config", str(mcp_file), "--tools", "Skill",
            "--allowedTools", *ALLOWED, "--disallowedTools", *DENIED,
            "--output-format", "stream-json", "--verbose"]


def shown(argv: List[str]) -> List[str]:
    """argv with the question shortened, for a dry run."""
    out = list(argv)
    q = out[2]
    out[2] = q if len(q) <= QUESTION_SHOWN else q[:QUESTION_SHOWN - 3] + "..."
    return out


def prepare_folder(folder: Path, skill_dir: Path) -> Path:
    """The question's folder with the skill copied in and the MCP config written; returns the config's path."""
    folder.mkdir(parents=True, exist_ok=True)
    install_skill(folder, skill_dir, SKILL_NAME)
    path = folder / MCP_FILE
    path.write_text(json.dumps(mcp_config(), indent=2) + "\n", encoding="utf-8")
    return path


@dataclass
class Answer:
    """One question's outcome, as run.json records it."""

    id: int
    outcome: str
    reason: Optional[str] = None
    session_id: Optional[str] = None
    resumed: Optional[str] = None           # a follow-up: the session it continued
    skill_used: bool = False
    served: List[str] = field(default_factory=list)
    tool_calls: Dict[str, int] = field(default_factory=dict)
    usage: Dict[str, Any] = field(default_factory=dict)
    seconds: float = 0.0
    limit_text: Optional[str] = None
    setup_warning: Optional[str] = None
    tool_warning: Optional[str] = None

    def record(self) -> Dict[str, Any]:
        return {"id": self.id, **{k: v for k, v in self.__dict__.items() if k != "id" and v not in (None, {}, [])}}


def classify(qid: int, log_text: str, exit_code: Optional[int], model: str) -> Answer:
    """The outcome from the transcript: refused, timed out, usage limit, not logged in, failed, or ok (a clean
    ending with an answer). Not loading the skill is recorded, never a failure."""
    t = read_transcript(log_text)
    s = read_stream(log_text)
    # The eval's own server is expected; any other MCP server, hook or plugin is the user's setup showing up.
    own = replace(t, mcp_servers=[m for m in t.mcp_servers if m != SERVER])
    counts: Dict[str, int] = {}
    for c in s.calls:
        counts[c.tool] = counts.get(c.tool, 0) + 1
    a = Answer(qid, FAILED, session_id=s.session_id, skill_used=s.skill_used, served=t.served,
               tool_calls=counts, usage={k: v for k, v in t.usage.items() if v is not None},
               setup_warning=setup_warning(own), tool_warning=transcript_warning(t, ALLOWED))
    clean = t.clean(exit_code)
    if t.refusal is not None:
        a.outcome, a.reason = REFUSED, t.refusal
    elif t.timeout is not None:
        a.outcome, a.reason = TIMED_OUT, t.timeout
    elif t.auth is not None and not clean:
        a.outcome, a.reason, a.limit_text = AUTH, "not logged in", t.auth
    elif t.limit and not clean:
        a.outcome, a.reason, a.limit_text = USAGE_LIMIT, "usage or rate limit", t.limit
    elif not clean:
        a.reason = t.ending(exit_code)
    elif not (s.answer or "").strip():
        a.reason = "no answer in the result event"
    else:
        a.outcome = OK
        if t.served and t.served != [model]:
            a.reason = f"asked for {model}, served by {', '.join(t.served)}"
    return a


def ask(qid: int, question: str, folder: Path, mcp_file: Path, log: Path, model: str, effort: str,
        extractor: Extractor, resume: Optional[str] = None) -> Answer:
    """Run one question's session in `folder` and classify it; the stream goes to `log`."""
    started = time.monotonic()
    try:
        code: Optional[int] = extractor(build_command(question, model, effort, mcp_file, resume), folder, log)
    except OSError as exc:
        a = Answer(qid, FAILED, reason=f"{type(exc).__name__}: {exc}")
    else:
        text = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        a = classify(qid, text, code, model)
    a.resumed = resume
    a.seconds = round(time.monotonic() - started, 1)
    return a
