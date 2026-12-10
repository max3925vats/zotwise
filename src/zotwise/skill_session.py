"""One model session of a pinned skill that reads a folder of inputs and writes one file (summaries, equations).

Shared by summaries and equations fill, so both classify a session the same way:
a fresh `claude -p` in a temp folder holding one batch's inputs and a copy of the skill; tools Read and Write
only (Write under acceptEdits reaches only the temp folder); the isolation options; the transcript kept; the
protected paths checked unchanged across the session; usage limit, login and refusal
recognised from the transcript. The one call that starts a model is the `Extractor` passed in; tests pass a fake.
"""

import logging
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Sequence

from .consolidate.session import AUTH, FAILED, OK, REFUSED, USAGE_LIMIT, SessionResult
from .ingest.extract import Extractor
from .ingest.protected import CHANGED, Watch, shown
from .ingest.skill import ISOLATION, display_path, install_skill
from .ingest.tools import tool_args, transcript_warning, wrote_outside
from .ingest.transcript import read_transcript, replied_failed, setup_warning

logger = logging.getLogger(__name__)

__all__ = ["AUTH", "FAILED", "OK", "REFUSED", "USAGE_LIMIT", "SessionResult", "SkillSession", "READ_WRITE"]

READ_WRITE = ("Read", "Write")


@dataclass(frozen=True)
class SkillSession:
    """Which skill a session runs, the file it writes and the tools it gets."""

    skill_name: str
    output: str
    tools: Sequence[str] = READ_WRITE

    def command(self, inputs: Path, out: Path, model: str, effort: str, cwd: Path) -> List[str]:
        prompt = f'/{self.skill_name} "{display_path(inputs, cwd)}" out="{display_path(out, cwd)}"'
        return ["claude", "-p", prompt, "--model", model, "--effort", effort,
                "--permission-mode", "acceptEdits", *tool_args(tuple(self.tools)), *ISOLATION,
                "--output-format", "stream-json", "--verbose"]

    def run(self, inputs: Path, tmp: Path, log: Path, protected: Sequence[Path], model: str, effort: str,
            extractor: Extractor, skill_dir: Path) -> SessionResult:
        """Copy the built `inputs` folder and the skill into `tmp`, run one session there, classify it.
        `tmp` is deleted afterwards on every outcome. The written file comes back in `proposals`."""
        started = time.monotonic()
        res = SessionResult(FAILED)
        folder, out = tmp / "inputs", tmp / self.output
        try:
            tmp.mkdir(parents=True, exist_ok=True)
            shutil.copytree(inputs, folder)
            install_skill(tmp, skill_dir, self.skill_name)
            log.parent.mkdir(parents=True, exist_ok=True)
            watch = Watch.start(protected)
            res.exit_code = extractor(self.command(folder, out, model, effort, tmp), tmp, log)
            verdict = watch.finish()
            changed = verdict.changed
            if verdict.warning:
                logger.warning("%s session: %s", self.skill_name, verdict.warning)
            self.classify(res, model, log, out)
            outside = wrote_outside(log, tmp)
            if outside is not None:
                res.outcome, res.reason = FAILED, outside
            if changed:
                res.outcome = FAILED
                res.reason = f"{CHANGED}: {shown(changed)}"
            return res
        except OSError as exc:
            res.outcome, res.reason = FAILED, f"{type(exc).__name__}: {exc}"
            return res
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
            res.seconds = round(time.monotonic() - started, 1)

    def classify(self, res: SessionResult, model: str, log: Path, out: Path) -> None:
        """ok only when the session ended cleanly, said no FAILED, served the asked model alone and wrote the file."""
        t = read_transcript(log.read_text(encoding="utf-8", errors="replace") if log.exists() else "")
        res.served, res.usage = t.served, t.usage
        res.setup_warning = setup_warning(t)
        res.tool_warning = transcript_warning(t, tuple(self.tools))
        if t.refusal is not None:
            # Anthropic's safety check stopped the session: reported as refused, nothing from it is stored.
            res.outcome, res.reason = REFUSED, t.refusal
            return
        if out.exists():
            res.proposals = out.read_text(encoding="utf-8", errors="replace")
        failed = replied_failed(t)
        clean = t.clean(res.exit_code)
        if t.auth is not None and not clean:
            # An expired login is not the batch's fault: no failure is counted; the run stops, exit 2.
            res.outcome, res.reason, res.limit_text = AUTH, "not logged in", t.auth
        elif failed is not None:
            res.reason = failed
        elif t.limit and not clean:
            res.outcome, res.reason, res.limit_text = USAGE_LIMIT, "usage or rate limit", t.limit
        elif not clean:
            res.reason = t.ending(res.exit_code)
        elif res.proposals is None:
            res.reason = f"no {self.output} written (exit {res.exit_code})"
        elif t.served != [model]:
            res.reason = f"asked for {model}, served by {', '.join(t.served) or 'nothing reported'}"
        else:
            res.outcome = OK
