"""The subscription route: one `claude -p` session of the pinned `paper-triage` skill
per batch of up to 25 candidates, through the shared skill-session runner (`skill_session.py`), so isolation,
the Read and Write tools, the protected paths and the classification (ok, usage limit, login, refusal, failed)
are those of summaries and equations. Tokens in and out come from the stream-json transcript's result event.
"""

import json
import logging
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

from ...config import REPO_ROOT, Config
from ...ingest.extract import Extractor
from ...ingest.protected import protected_paths
from ...logs.slim import slim_after_session
from ...skill_session import AUTH, FAILED, OK, REFUSED, USAGE_LIMIT, SessionResult, SkillSession
from .inputs import OUTPUT_FILE, aliased, aliases, verdicts_for, write_inputs
from .store import Usage
from .validate import Checked, Options, check_lines
from ...session_tmp import session_tmp

logger = logging.getLogger(__name__)

TRIAGE_SKILL_DIR = REPO_ROOT / "skill" / "paper-triage"
SKILL_NAME = "paper-triage"
SESSION = SkillSession(SKILL_NAME, OUTPUT_FILE)
__all__ = ["AUTH", "FAILED", "OK", "REFUSED", "USAGE_LIMIT", "SESSION", "TRIAGE_SKILL_DIR", "SessionOutcome",
           "run_batch", "skill_missing", "skill_version"]


_VERSION = re.compile(r"^Version (\d+\.\d+\.\d+)\.?\s*$", re.M)


def skill_version(skill_dir: Path) -> str:
    """The version SKILL.md declares ("Version 0.1.0."), else the one in PINNED, else "unknown"."""
    for name, pattern in (("SKILL.md", _VERSION), ("PINNED", re.compile(r"-v(\d+\.\d+\.\d+)\b"))):
        try:
            found = pattern.findall((skill_dir / name).read_text(encoding="utf-8"))
        except OSError:
            continue
        if len(set(found)) == 1:
            return found[0]
    return "unknown"


def skill_missing(skill_dir: Path) -> str:
    if (skill_dir / "SKILL.md").is_file():
        return ""
    return f"{skill_dir} has no SKILL.md: the paper-triage skill is not pinned"


@dataclass
class SessionOutcome:
    outcome: str
    reason: str = ""
    limit_text: str = ""
    checked: Checked = field(default_factory=Checked)
    usage: Usage = field(default_factory=Usage)
    seconds: float = 0.0
    served: Sequence[str] = ()


def _usage(res: SessionResult) -> Usage:
    u = Usage()
    u.add(res.usage or {})
    return u


def run_batch(cfg: Config, records: Sequence[Dict[str, Any]], hubs_text: Optional[str], options: Options,
              label: str, model: str, effort: str, extractor: Extractor, skill_dir: Path = TRIAGE_SKILL_DIR,
              logs: Optional[Path] = None, interests: Optional[str] = None) -> SessionOutcome:
    """One session over `records`; its transcript and output are kept under `logs` as <label>.log and
    <label>.verdicts.jsonl, with <label>.aliases.json to read the output's ids. The candidates are sent under
    aliases seeded from `label`, the batch's id. The output is validated only when the session was ok."""
    logs = logs or cfg.data_dir / "logs" / "triage"
    built = session_tmp(cfg.data_dir) / f"triage-{label}-inputs"
    alias_of = aliases(label, [int(r["cand_id"]) for r in records])
    back = {a: c for c, a in alias_of.items()}
    try:
        write_inputs(built, aliased(records, alias_of), hubs_text, interests)
        res = SESSION.run(built, session_tmp(cfg.data_dir) / f"triage-{label}", logs / f"{label}.log",
                          protected_paths(cfg), model, effort, extractor, skill_dir)
        # The session is classified; nothing in this run reads its transcript again.
        slim_after_session(logs / f"{label}.log", cfg.keep_full_transcripts)
    finally:
        shutil.rmtree(built, ignore_errors=True)
    if res.setup_warning:
        logger.warning("triage %s: the session loaded the user's own setup: %s", label, res.setup_warning)
    if res.tool_warning:
        logger.warning("triage %s: %s", label, res.tool_warning)
    if res.proposals is not None:
        logs.mkdir(parents=True, exist_ok=True)
        (logs / f"{label}.{OUTPUT_FILE}").write_text(res.proposals, encoding="utf-8")
        (logs / f"{label}.aliases.json").write_text(json.dumps({str(a): c for a, c in sorted(back.items())}),
                                                    encoding="utf-8")
    out = SessionOutcome(res.outcome, res.reason or "", res.limit_text or "", usage=_usage(res),
                         seconds=res.seconds or 0.0, served=tuple(res.served or ()))
    batch = {int(r["cand_id"]) for r in records}
    if res.outcome == OK:
        # The verdicts the skill gives: read or not from 0.3.0 on.
        out.checked = check_lines(res.proposals or "", batch, options, back, verdicts_for(skill_version(skill_dir)))
    else:
        out.checked = Checked(missing=sorted(batch))
    return out
