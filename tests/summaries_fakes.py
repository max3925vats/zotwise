"""A fake summaries session and an environment for the summaries tests. No test runs claude.

The environment is a small extracted and rendered library (fake Zotero, fake extraction), as consolidate's.
Every paper is the hand-made 0.6.0 fixture, so every concept is carried by every paper: three papers give
fifteen concepts with three papers each (short explainers), five papers give five each (long explainers).
"""

import io
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ruamel.yaml import YAML

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import AUTH_EXPIRED, FakeExtractor, FakeZotero, assistant, config, result
from refs_fakes import FakeCrossref, FakeOpenAlex

LONG_HEADINGS = ("What it is", "How it works", "Variants and related ideas", "Pitfalls and practical notes")


def library(tmp: Path, keys: Sequence[str] = ("K1", "K2", "K3")):
    """(config, fake Zotero, skill folder) for a rendered library of these papers."""
    z = FakeZotero(tmp / "Zotero" / "storage")
    (tmp / "vault").mkdir(exist_ok=True)
    for key in keys:
        z.item(key)
    cfg = config(tmp)
    add(cfg, z, ())
    skill = tmp / "skill" / "summarize-concepts"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: summarize-concepts\n---\nfake\n")
    return cfg, z, skill


def add(cfg, z: FakeZotero, keys: Sequence[str]) -> None:
    """Add these papers to Zotero and extract and render them (and the library's others not yet done)."""
    for key in keys:
        z.item(key)
    code = run_ingest(cfg, Options(limit=20), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0


def rows(folder: Path) -> List[Dict[str, str]]:
    lines = (folder / "concepts.tsv").read_text().splitlines()
    head = lines[0].split("\t")
    return [dict(zip(head, line.split("\t"))) for line in lines[1:]]


def packet_keys(text: str) -> List[str]:
    """The item keys of a full packet's paper blocks (an explainer-only packet names none)."""
    return re.findall(r"^## (\S+)$", text, re.M)


def good_summary(keys: Sequence[str]) -> Dict[str, Any]:
    a, b = keys[0], keys[-1]
    return {
        "in_library": f"Papers use the term for the drying of water near large hydrophobic solutes [@{a}; @{b}]. "
                      f"Most of them treat it as a theoretical construct tested by simulation [@{a}].",
        "roles": [f"Model system in theory papers on salt mediated binding and its length scale [@{a}]",
                  f"Reference case for comparing simulation and mean field predictions [@{b}]"],
        "development": f"Early work set out the theory and its length scale argument [@{a}]. "
                       f"Later papers tested it in simulations of larger solutes [@{b}].",
        "agreements": "The papers do not disagree on this concept.",
        "cited": sorted({a, b}),
    }


def good_explainer(tier: str) -> Dict[str, Any]:
    if tier == "long":
        body = []
        for h in LONG_HEADINGS:
            body += [f"## {h}", " ".join(["The concept is described here in plain terms for a reader new to it."] * 24), ""]
        return {"explainer": "\n".join(body), "explainer_kind": "long"}
    return {"explainer": " ".join(["A short explanation of what the concept is and how it is used."] * 8),
            "explainer_kind": "short"}


Make = Callable[[Dict[str, str], List[str]], Dict[str, Any]]


def default_make(row: Dict[str, str], keys: List[str]) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"concept_key": row["concept_key"]}
    if row["due"] in ("summary", "both"):
        entry.update(good_summary(keys))
    if row["due"] in ("explainer", "both"):
        entry.update(good_explainer(row["explainer_tier"]))
    return entry


def dump(entries: List[Any]) -> str:
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    yaml.width = 100_000
    buf = io.StringIO()
    yaml.dump(entries, buf)
    return buf.getvalue()


class FakeSummarize:
    """Acts out one session per call. `mode`: ok (writes the entries `make` gives for each concepts.tsv row),
    limit, auth, failed_reply, mismatch, no_file, refused, stray (also writes into data/ outside its folder), bad_yaml.
    `modes`, when given, is one mode per call in order. `refuse_if`, when given, gets the session's concept
    names (concepts.tsv order) and makes the session refused when it returns True, whatever the mode: a trigger
    concept refuses every batch it is in. Records argv, cwd and the input files each saw."""

    def __init__(self, mode: str = "ok", make: Make = default_make, modes: Optional[List[str]] = None,
                 data_dir: Optional[Path] = None, model: str = DEFAULT_CONSOLIDATE_MODEL,
                 refuse_if: Optional[Callable[[List[str]], bool]] = None):
        self.mode, self.make, self.modes, self.data_dir, self.model = mode, make, modes, data_dir, model
        self.refuse_if = refuse_if
        self.calls: List[List[str]] = []
        self.seen: List[Dict[str, str]] = []

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        mode = self.modes[len(self.calls)] if self.modes else self.mode
        self.calls.append(argv)
        prompt = argv[2]
        folder = Path(re.search(r'^/summarize-concepts "([^"]+)"', prompt).group(1))
        out = Path(re.search(r'out="([^"]+)"', prompt).group(1))
        folder = folder if folder.is_absolute() else cwd / folder
        out = out if out.is_absolute() else cwd / out
        self.seen.append({p.relative_to(folder).as_posix(): p.read_text()
                          for p in sorted(folder.rglob("*")) if p.is_file()})
        if self.refuse_if is not None and self.refuse_if([r["canonical"] for r in rows(folder)]):
            mode = "refused"
        served = "claude-sonnet-5-5" if mode == "mismatch" else self.model
        lines = [json.dumps({"type": "system", "subtype": "init", "model": served, "tools": ["Read", "Write"]}),
                 assistant(served)]
        code = 0
        if mode in ("ok", "mismatch", "stray", "bad_yaml"):
            entries = []
            for row in rows(folder):
                keys = packet_keys((folder / "packets" / row["packet"]).read_text())
                entries.append(self.make(row, keys))
            out.write_text("{not: yaml: [" if mode == "bad_yaml" else dump(entries))
            lines.append(result(str(out), extra={"usage": {"input_tokens": 10, "output_tokens": 20},
                                                 "num_turns": 4, "total_cost_usd": 0.25}))
            if mode == "stray":
                (self.data_dir / "concepts_merges.yaml").write_text("- relate: [a, b]\n")
        elif mode == "limit":
            lines.append(result("Claude AI usage limit reached|1760400000", is_error=True))
            code = 1
        elif mode == "auth":
            # The expired-login session (ingest_fakes.AUTH_EXPIRED): no model turn, exit 1.
            lines = AUTH_EXPIRED.read_text().splitlines()
            code = 1
        elif mode == "refused":
            # The file is written, then the safety check stops the session (fallback event).
            out.write_text("[]\n")
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_fallback", "trigger": "refusal",
                                  "original_model": served, "fallback_model": "claude-opus-5"}),
                      result("FAILED: stopped")]
        elif mode == "failed_reply":
            lines.append(result("FAILED: concepts.tsv unreadable"))
        elif mode == "no_file":
            lines.append(result("done"))
        log_path.write_text("\n".join(lines) + "\n")
        return code
