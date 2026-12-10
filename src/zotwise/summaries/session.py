"""One summaries session, run like a consolidate session.

A fresh `claude -p` in a temp folder holding one batch's inputs and a copy of the pinned skill; the session
reads there and writes summaries.yaml there; the transcript is kept. Its tools are Read and Write only
(packets are read whole, so no search is needed). The session itself and its classification are shared with
the equations fill pass (`skill_session.py`); the one call that starts a model is the `Extractor` passed in.
"""

from pathlib import Path
from typing import List, Sequence

from ..config import REPO_ROOT
from ..ingest.extract import Extractor
from ..skill_session import AUTH, FAILED, OK, REFUSED, USAGE_LIMIT, SessionResult, SkillSession

SUMMARIES_SKILL_DIR = REPO_ROOT / "skill" / "summarize-concepts"
SKILL_NAME = "summarize-concepts"
SUMMARIES_TOOLS = ("Read", "Write")
OUTPUT = "summaries.yaml"
SESSION = SkillSession(SKILL_NAME, OUTPUT, SUMMARIES_TOOLS)
__all__ = ["AUTH", "FAILED", "OK", "REFUSED", "USAGE_LIMIT", "SessionResult", "run_session", "build_command",
           "skill_missing"]


def build_command(inputs: Path, out: Path, model: str, effort: str, cwd: Path) -> List[str]:
    return SESSION.command(inputs, out, model, effort, cwd)


def skill_missing(skill_dir: Path) -> str:
    """The refusal message while the skill is not pinned; empty when it is."""
    if (skill_dir / "SKILL.md").is_file():
        return ""
    return (f"{skill_dir} has no SKILL.md: the summarize-concepts skill is not pinned yet. "
            "It is drafted in the lab and pinned from there; until then only `zotwise summaries "
            "--dry-run` and `zotwise summaries status` run.")


def run_session(inputs: Path, tmp: Path, log: Path, protected: Sequence[Path], model: str, effort: str,
                extractor: Extractor, skill_dir: Path = SUMMARIES_SKILL_DIR) -> SessionResult:
    """Copy the built `inputs` folder and the skill into `tmp`, run one session there, classify it.
    `tmp` is deleted afterwards on every outcome. The written file comes back in `proposals`."""
    return SESSION.run(inputs, tmp, log, protected, model, effort, extractor, skill_dir)
