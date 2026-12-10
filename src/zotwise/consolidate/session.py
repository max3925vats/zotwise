"""One consolidate session, run like an extraction.

A fresh `claude -p` in a temp folder holding the inputs and a copy of the skill; the session reads there and
writes one file per part into proposals/ there (skill 0.2.0), or proposals.yaml
alone (a skill before 0.2.0, read as one part); the transcript is kept. The part files are read on every
ending, a refusal included, so a run that stops partway keeps what it wrote. Its tools are Read, Write and Bash
pre-approved for the read-only search commands only, so the restriction does not depend on what the session
chooses to use (see `ingest/tools.py`). The protected paths (`ingest/protected.py`) are checked unchanged across
the session.
The one call that starts a model is the `Extractor` passed in; tests pass a fake.
"""

import logging
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from ..config import REPO_ROOT
from ..ingest.extract import Extractor
from ..ingest.protected import CHANGED, Watch, shown
from ..ingest.skill import ISOLATION, display_path, install_skill
from ..ingest.tools import CONSOLIDATE_TOOLS, tool_args, transcript_warning, wrote_outside
from ..ingest.transcript import AUTH_FAILED, read_transcript, replied_failed, setup_warning
from .inputs import PARTS, read_parts_table

logger = logging.getLogger(__name__)

CONSOLIDATE_SKILL_DIR = REPO_ROOT / "skill" / "consolidate"
SKILL_NAME = "consolidate"
PROPOSALS = "proposals.yaml"
PARTS_DIR = "proposals"
OK, FAILED, USAGE_LIMIT = "ok", "failed", "usage_limit"
# The safety check stopped the session; nothing from it is stored.
REFUSED = "refused"
# `claude` is not logged in. Not a failure; the run stops.
AUTH = AUTH_FAILED


def build_command(inputs: Path, out: Path, parts: Path, model: str, effort: str, cwd: Path) -> List[str]:
    """argv for one session. Read, Write under acceptEdits (so only inside the temp folder), and Bash for the
    read-only search commands; no other tool exists in the session. Any command not pre-approved needs
    approval, which a non-interactive session never gets. `out=` stays for a skill before 0.2.0, which
    ignores `parts=`; 0.2.0 ignores `out=`."""
    prompt = (f'/consolidate "{display_path(inputs, cwd)}" out="{display_path(out, cwd)}" '
              f'parts="{display_path(parts, cwd)}/"')
    return ["claude", "-p", prompt, "--model", model, "--effort", effort,
            "--permission-mode", "acceptEdits", *tool_args(CONSOLIDATE_TOOLS), *ISOLATION, "--output-format", "stream-json", "--verbose"]


@dataclass
class SessionResult:
    outcome: str
    reason: Optional[str] = None
    # The text of the one file a summaries or equations session writes (skill_session.py); consolidate fills
    # `parts` instead.
    proposals: Optional[str] = None
    # Consolidate: the part files written, in parts.tsv order: [(file name, text), ...]. A skill before 0.2.0 that wrote
    # proposals.yaml alone gives [("proposals.yaml", text)].
    parts: List[Tuple[str, str]] = field(default_factory=list)
    # Every part the session was asked for, in order (parts.tsv), or ["proposals.yaml"] for an older skill.
    part_names: List[str] = field(default_factory=list)
    # The session stopped partway (a refusal, a usage limit, an error ending) on the model asked for alone:
    # the parts written before the stop may be applied.
    partway: bool = False
    served: List[str] = field(default_factory=list)
    usage: Dict[str, Any] = field(default_factory=dict)
    exit_code: Optional[int] = None
    limit_text: Optional[str] = None
    setup_warning: Optional[str] = None   # the user's own Claude Code setup showed up
    tool_warning: Optional[str] = None    # a tool or command outside the session's list
    seconds: float = 0.0


def run_session(inputs: Path, tmp: Path, log: Path, protected: Sequence[Path], model: str, effort: str,
                extractor: Extractor, skill_dir: Path = CONSOLIDATE_SKILL_DIR) -> SessionResult:
    """Copy the built `inputs` folder and the skill into `tmp`, run one session there, classify it.
    `tmp` is deleted afterwards on every outcome."""
    started = time.monotonic()
    res = SessionResult(FAILED)
    folder, out, parts = tmp / "inputs", tmp / PROPOSALS, tmp / PARTS_DIR
    try:
        tmp.mkdir(parents=True, exist_ok=True)
        shutil.copytree(inputs, folder)
        # Created before the session, so the skill's first Write lands in a folder that exists.
        parts.mkdir()
        install_skill(tmp, skill_dir, SKILL_NAME)
        log.parent.mkdir(parents=True, exist_ok=True)
        watch = Watch.start(protected)
        res.exit_code = extractor(build_command(folder, out, parts, model, effort, tmp), tmp, log)
        verdict = watch.finish()
        changed = verdict.changed
        if verdict.warning:
            logger.warning("consolidate session: %s", verdict.warning)
        _read_parts(res, read_parts_table(folder / PARTS), parts, out)
        _classify(res, model, log)
        outside = wrote_outside(log, tmp)
        if outside is not None:
            res.outcome, res.partway, res.reason = FAILED, False, outside
        if changed:
            # Something outside the folder changed: nothing from this session is applied.
            res.outcome, res.partway = FAILED, False
            res.reason = f"{CHANGED}: {shown(changed)}"
        return res
    except OSError as exc:
        res.outcome, res.reason = FAILED, f"{type(exc).__name__}: {exc}"
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        res.seconds = round(time.monotonic() - started, 1)


def _read_parts(res: SessionResult, names: List[str], parts: Path, out: Path) -> None:
    """The part files present, in parts.tsv order; a file the table does not name is ignored. With no part
    file at all, proposals.yaml as the one part (a skill before 0.2.0)."""
    res.part_names = list(names)
    res.parts = [(n, (parts / n).read_text(encoding="utf-8", errors="replace")) for n in names
                 if (parts / n).is_file()]
    if not res.parts and out.is_file():
        res.part_names = [PROPOSALS]
        res.parts = [(PROPOSALS, out.read_text(encoding="utf-8", errors="replace"))]


def _classify(res: SessionResult, model: str, log: Path) -> None:
    """ok only when the session ended cleanly, said no FAILED, served the asked model alone and wrote at least
    one part. A model other than the one asked for fails the run: decisions are applied without review.
    A refusal, a usage limit or an error ending sets `partway` when every model served is the one asked for."""
    t = read_transcript(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "")
    res.served, res.usage = t.served, t.usage
    res.setup_warning = setup_warning(t)
    res.tool_warning = transcript_warning(t, CONSOLIDATE_TOOLS)
    # Only parts written by the model asked for may be applied; a transcript naming no model proves nothing.
    asked_only = t.served == [model]
    if t.refusal is not None:
        res.outcome, res.reason, res.partway = REFUSED, t.refusal, asked_only
        return
    failed = replied_failed(t)
    clean = t.clean(res.exit_code)
    if t.auth is not None and not clean:
        # The login, not the batch: no item counts as failed; the run stops, exit 2.
        res.outcome, res.reason, res.limit_text = AUTH, "not logged in", t.auth
    elif failed is not None:
        res.reason = failed
    elif t.limit and not clean:
        res.outcome, res.reason, res.limit_text = USAGE_LIMIT, "usage or rate limit", t.limit
        res.partway = asked_only
    elif not clean:
        res.reason, res.partway = t.ending(res.exit_code), asked_only
    elif not res.parts:
        res.reason = f"no part or {PROPOSALS} written (exit {res.exit_code})"
    elif t.served != [model]:
        res.reason = f"asked for {model}, served by {', '.join(t.served) or 'nothing reported'}"
    else:
        res.outcome = OK
