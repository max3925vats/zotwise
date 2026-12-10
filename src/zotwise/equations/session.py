"""One equations fill session, run like a summaries session: the same `skill_session.SkillSession`, so the
isolation, the Read and Write tools, the protected paths and the usage limit, login and refusal classification
are shared, not copied."""

from pathlib import Path
from typing import Sequence

from ..config import REPO_ROOT
from ..ingest.extract import Extractor
from ..skill_session import AUTH, FAILED, OK, REFUSED, USAGE_LIMIT, SessionResult, SkillSession
from .checks import OUTPUT

EQUATIONS_SKILL_DIR = REPO_ROOT / "skill" / "transcribe-equations"
SKILL_NAME = "transcribe-equations"
SESSION = SkillSession(SKILL_NAME, OUTPUT)
__all__ = ["AUTH", "FAILED", "OK", "REFUSED", "USAGE_LIMIT", "SessionResult", "run_session", "skill_missing",
           "EQUATIONS_SKILL_DIR", "SESSION"]


def skill_missing(skill_dir: Path) -> str:
    """The refusal message while the skill is not pinned; empty when it is."""
    if (skill_dir / "SKILL.md").is_file():
        return ""
    return (f"{skill_dir} has no SKILL.md: the transcribe-equations skill is not pinned yet. "
            "It is drafted in the lab and pinned from there; until then only `zotwise equations fill "
            "--dry-run`, `zotwise equations status` and `zotwise experiment equations --skill-dir` run.")


def run_session(inputs: Path, tmp: Path, log: Path, protected: Sequence[Path], model: str, effort: str,
                extractor: Extractor, skill_dir: Path = EQUATIONS_SKILL_DIR) -> SessionResult:
    return SESSION.run(inputs, tmp, log, protected, model, effort, extractor, skill_dir)
