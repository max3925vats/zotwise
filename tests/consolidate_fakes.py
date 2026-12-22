"""A fake consolidate session and an environment for the consolidate tests. No test runs claude.

The environment is a small extracted and rendered library (fake Zotero, fake extraction), so concepts.yaml,
notenames.yaml, concepts_review.tsv and the inventory exist as a real render leaves them. Every paper is the
hand-made 0.6.0 fixture, so the vocabulary is its fifteen concepts.
"""

import io
import json
import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import AUTH_EXPIRED, FakeExtractor, FakeZotero, assistant, config, result
from refs_fakes import FakeCrossref, FakeOpenAlex

KEYS = ("K1", "K2", "K3")


def library(tmp: Path):
    """(config, fake Zotero, skill folder) for a rendered three-paper library."""
    z = FakeZotero(tmp / "Zotero" / "storage")
    (tmp / "vault").mkdir()
    for key in KEYS:
        z.item(key)
    cfg = config(tmp)
    code = run_ingest(cfg, Options(limit=5), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0
    skill = tmp / "skill" / "consolidate"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: consolidate\n---\nfake\n")
    return cfg, z, skill


class FakeConsolidate:
    """Acts out one session. `mode`: ok (writes `text` to the out path), limit, auth, failed_reply, mismatch,
    no_file, refused, stray (also writes into data/ outside its folder), exit_error. With `parts` (a list of
    (file name, text)) a skill 0.2.0 session: it writes those files into the parts folder instead of `text`
    to the out path, in every mode that writes, the limit and the refusal included. Records argv, the working
    directory and the input files it saw."""

    def __init__(self, text: str = "[]\n", mode: str = "ok", model: str = DEFAULT_CONSOLIDATE_MODEL,
                 data_dir: Optional[Path] = None, parts: Optional[Sequence[Tuple[str, str]]] = None):
        self.text, self.mode, self.model, self.data_dir = text, mode, model, data_dir
        self.parts = parts
        self.calls: List[List[str]] = []
        self.cwds: List[Path] = []
        self.seen: List[Dict[str, str]] = []

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        self.calls.append(argv)
        self.cwds.append(cwd)
        prompt = argv[2]
        folder = Path(re.search(r'^/consolidate "([^"]+)"', prompt).group(1))
        out = Path(re.search(r'out="([^"]+)"', prompt).group(1))
        folder = folder if folder.is_absolute() else cwd / folder
        out = out if out.is_absolute() else cwd / out
        parts = Path(re.search(r'parts="([^"]+)"', prompt).group(1))
        parts = parts if parts.is_absolute() else cwd / parts
        self.seen.append({p.name: p.read_text() for p in sorted(folder.iterdir())})

        def write() -> None:
            if self.parts is None:
                out.write_text(self.text)
                return
            for name, text in self.parts:
                (parts / name).write_text(text)

        served = "claude-sonnet-5-5" if self.mode == "mismatch" else self.model
        lines = [json.dumps({"type": "system", "subtype": "init", "model": served}), assistant(served)]
        code = 0
        if self.mode in ("ok", "mismatch", "stray", "exit_error"):
            write()
            lines.append(result(str(out), extra={"usage": {"input_tokens": 10, "output_tokens": 20},
                                                 "num_turns": 4, "total_cost_usd": 0.5}))
            if self.mode == "stray":
                (self.data_dir / "concepts_merges.yaml").write_text("- relate: [a, b]\n")
            if self.mode == "exit_error":
                code = 1
        elif self.mode == "limit":
            if self.parts is not None:
                write()
            lines.append(result("Claude AI usage limit reached|1760400000", is_error=True))
            code = 1
        elif self.mode == "auth":
            # The expired-login session (ingest_fakes.AUTH_EXPIRED): no model turn, exit 1.
            lines = AUTH_EXPIRED.read_text().splitlines()
            code = 1
        elif self.mode == "refused":
            # The file is written, then the safety check stops the session (fallback event).
            write()
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_fallback", "trigger": "refusal",
                                  "original_model": served, "fallback_model": "claude-opus-5"}),
                      result("FAILED: stopped")]
        elif self.mode == "failed_reply":
            lines.append(result("FAILED: vocabulary.tsv unreadable"))
        elif self.mode == "no_file":
            lines.append(result("done"))
        log_path.write_text("\n".join(lines) + "\n")
        return code
