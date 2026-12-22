"""A fake equations fill session, a fake page renderer and a small corpus for the equations tests. No test runs
claude or pdftoppm.

The corpus is written directly: extraction JSONs under data/out/0.6.0/ with their items in the Zotero snapshot,
the items' attachment keys in state.sqlite, and one PDF file per attachment folder in a fake Zotero storage.
"""

import io
import json
import re
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence

from ruamel.yaml import YAML

from zotwise.config import DEFAULT_CONSOLIDATE_MODEL, Config
from zotwise.ingest import state as st

from conftest import zotero_item
from ingest_fakes import AUTH_EXPIRED, assistant, config, result

EXTRACTED_AT = "2026-11-01T10:00:00Z"


def equation(label: Optional[str], expression: Optional[str] = None, page: Optional[int] = 3,
             defines: str = "the rate", symbols: Sequence[Sequence[str]] = (("k", "rate constant"),)) -> Dict[str, Any]:
    loc = f"p. 12; PDF p. {page}; 2. Theory" if page is not None else "Section 2"
    return {"label": label, "expression": expression, "defines": defines,
            "symbols": [{"symbol": s, "meaning": m} for s, m in symbols], "derived_from": [],
            "derivation_note": None, "evidence_location": loc}


def write_record(cfg: Config, key: str, eqs: List[Dict[str, Any]], extracted_at: str = EXTRACTED_AT,
                 version: str = "0.6.0") -> Path:
    """The extraction JSON, and the item in the Zotero snapshot with a PDF, so it is in the corpus."""
    folder = cfg.out_dir / version
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{key}.json"
    path.write_text(json.dumps({"source": {"item_key": key, "extracted_at": extracted_at}, "key_equations": eqs}))
    snapshot(cfg, key)
    return path


def snapshot(cfg: Config, *keys: str) -> None:
    """Add these items to the Zotero snapshot (inventory.json), each with one existing PDF."""
    path = cfg.zotero_out_dir / "inventory.json"
    data = json.loads(path.read_text()) if path.exists() else {"collections": [], "items": []}
    have = {i["item_key"] for i in data["items"]}
    data["items"] += [zotero_item(k, f"Paper {k}", [("A", "Author")], 2020, attachment_key=f"A{k}")
                      for k in keys if k not in have]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def add_item(cfg: Config, key: str, pdfs: int = 1) -> None:
    """The item in state.sqlite with attachment A<key>, and `pdfs` PDF files in its storage folder."""
    conn = st.connect(cfg.state_path)
    try:
        conn.execute("INSERT OR REPLACE INTO items (item_key, attachment_key) VALUES (?, ?)", (key, f"A{key}"))
        conn.commit()
    finally:
        conn.close()
    folder = cfg.zotero_data_dir / "storage" / f"A{key}"
    folder.mkdir(parents=True, exist_ok=True)
    for i in range(pdfs):
        (folder / f"paper{i}.pdf").write_bytes(b"%PDF-1.4 fake")


def environment(tmp: Path) -> tuple:
    """(config, skill folder) with an empty corpus."""
    cfg = config(tmp)
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    skill = tmp / "skill" / "transcribe-equations"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: transcribe-equations\n---\nfake\n")
    return cfg, skill


class FakeRenderer:
    """Writes a stand-in PNG for each call and records (pdf name, page); pages in `fail` raise PageError."""

    def __init__(self, fail: Sequence[int] = ()):
        self.calls: List[tuple] = []
        self.fail = set(fail)

    def __call__(self, pdf: Path, page: int, png: Path) -> None:
        from zotwise.equations.pages import PageError
        self.calls.append((pdf.parent.name, page))
        if page in self.fail:
            raise PageError(f"pdftoppm page {page}: Wrong page range given")
        png.parent.mkdir(parents=True, exist_ok=True)
        png.write_bytes(b"\x89PNG fake")


def rows(folder: Path) -> List[List[str]]:
    return [line.split("\t") for line in (folder / "equations.tsv").read_text().splitlines()]


def good(row: List[str]) -> Dict[str, Any]:
    return {"id": row[0], "status": "transcribed", "expression": "k = \\frac{a}{b}", "confidence": "high",
            "unlisted_symbols": [], "note": None}


Make = Callable[[List[str]], Optional[Dict[str, Any]]]


def dump(entries: List[Any]) -> str:
    yaml = YAML(typ="safe", pure=True)
    yaml.default_flow_style = False
    buf = io.StringIO()
    yaml.dump(entries, buf)
    return buf.getvalue()


class FakeTranscribe:
    """Acts out one session per call. `mode` (or `modes`, one per call): ok (writes `make(row)` for each tsv row;
    a None from make leaves the id out), limit, auth, refused, bad_yaml, failed_reply, stray (ok, and writes
    into data/ outside its folder). Records argv and the tsv rows and page files each session saw."""

    def __init__(self, mode: str = "ok", make: Make = good, modes: Optional[List[str]] = None,
                 data_dir: Optional[Path] = None, model: str = DEFAULT_CONSOLIDATE_MODEL):
        self.mode, self.make, self.modes, self.data_dir, self.model = mode, make, modes, data_dir, model
        self.calls: List[List[str]] = []
        self.seen: List[Dict[str, Any]] = []

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        mode = self.modes[len(self.calls)] if self.modes else self.mode
        self.calls.append(argv)
        prompt = argv[2]
        folder = Path(re.search(r'^/transcribe-equations "([^"]+)"', prompt).group(1))
        out = Path(re.search(r'out="([^"]+)"', prompt).group(1))
        folder = folder if folder.is_absolute() else cwd / folder
        out = out if out.is_absolute() else cwd / out
        self.seen.append({"rows": rows(folder), "pages": sorted(p.name for p in (folder / "pages").iterdir()),
                          "files": sorted(p.relative_to(folder).as_posix() for p in folder.rglob("*") if p.is_file())})
        lines = [json.dumps({"type": "system", "subtype": "init", "model": self.model, "tools": ["Read", "Write"]}),
                 assistant(self.model)]
        code = 0
        if mode in ("ok", "bad_yaml", "stray"):
            entries = [e for e in (self.make(r) for r in rows(folder)) if e is not None]
            out.write_text("{not: yaml: [" if mode == "bad_yaml" else dump(entries))
            lines.append(result(str(out), extra={"usage": {"input_tokens": 10, "output_tokens": 20},
                                                 "total_cost_usd": 0.1}))
            if mode == "stray":
                (self.data_dir / "summaries.sqlite").write_text("x")
        elif mode == "limit":
            lines.append(result("Claude AI usage limit reached|1760400000", is_error=True))
            code = 1
        elif mode == "auth":
            lines = AUTH_EXPIRED.read_text().splitlines()
            code = 1
        elif mode == "refused":
            out.write_text("[]\n")
            lines += [json.dumps({"type": "system", "subtype": "model_refusal_fallback", "trigger": "refusal",
                                  "original_model": self.model, "fallback_model": "claude-opus-5"}),
                      result("FAILED: stopped")]
        elif mode == "failed_reply":
            lines.append(result("FAILED: equations.tsv unreadable"))
        log_path.write_text("\n".join(lines) + "\n")
        return code
