"""Input modes: `zotwise experiment run --input pdf|md|mixed`, with the fake
Zotero API and a fake session that reads what its prompt names. No test runs claude."""

import io
import json
import re
import shutil
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pytest
from pypdf import PdfWriter

from zotwise.config import ConfigError, load_config
from zotwise.experiment.docling import NO_MARKDOWN, find_markdown, frontmatter_key
from zotwise.experiment.metrics import load_runs
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.input_modes import lines_covered
from zotwise.ingest.skill import SKILL_DIR, skill_name
from zotwise.ingest.transcript import read_transcript
from zotwise.refs.run import Clients

from ingest_fakes import FIXTURE_060, MODEL, FakeExtractor, FakeZotero, _event, assistant, config, result
from refs_fakes import FakeCrossref, FakeOpenAlex

MD_TEXT = '---\nzotero_key: "{key}"\ntitle: x\n---\n# Title\nline a\n$$ x = y $$\nline c\n'
LINES = 8


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _pdf(pages: int) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(100, 100)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


def _add_markdown(cfg, key: str, text: Optional[str], tmp: Path) -> None:
    """A text/markdown attachment on the item in the snapshot, as zotero inventory records one."""
    inv_path = cfg.zotero_out_dir / "inventory.json"
    inv = json.loads(inv_path.read_text())
    path = tmp / "Zotero" / "storage" / f"MD{key}" / f"{key}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else MD_TEXT.format(key=key), encoding="utf-8")
    for item in inv["items"]:
        if item["item_key"] == key:
            item["attachments"].append({"attachment_key": f"MD{key}", "link_mode": "imported_file",
                                        "content_type": "text/markdown", "filename": path.name, "path": str(path),
                                        "is_pdf": False, "exists": True})
    inv_path.write_text(json.dumps(inv))


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", pdf=_pdf(3))
    z.item("K2")
    z.item("K3")
    cfg = config(tmp_path)
    assert run_ingest(cfg, Options(limit=3), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    _add_markdown(cfg, "K1", None, tmp_path)
    _add_markdown(cfg, "K2", "# a web-plugin Markdown, no frontmatter\n", tmp_path)
    lab = tmp_path / "lab"
    for name in ("md-paper-extract", "paper-extract-mixed"):
        (lab / name).mkdir(parents=True)
        text = (SKILL_DIR / "SKILL.md").read_text().replace("name: paper-extract\n", f"name: {name}\n", 1)
        (lab / name / "SKILL.md").write_text(text.replace('"skill_version": "0.6.1"', '"skill_version": "0.1.0"'))
    return tmp_path, cfg, lab


class ModeSession:
    """Reads the file its prompt names (offset and limit per `reads`), the PDF pages in `pdf_pages` when the prompt
    gives `pdf=`, and writes the fixture record with the given hash and key. Records what the folder held."""

    def __init__(self, reads: Optional[List[Tuple[Optional[int], Optional[int]]]] = None,
                 pdf_pages: Optional[str] = None):
        self.reads = reads if reads is not None else [(None, None)]
        self.pdf_pages = pdf_pages
        self.prompts: List[str] = []
        self.folders: List[List[str]] = []

    def __call__(self, argv: List[str], cwd: Path, log_path: Path) -> int:
        prompt = argv[2]
        self.prompts.append(prompt)
        self.folders.append(sorted(p.relative_to(cwd).as_posix() for p in cwd.rglob("*") if p.is_file()))
        given = re.match(r'/\S+ "([^"]+)"', prompt).group(1)
        out = cwd / re.search(r'out="([^"]+)"', prompt).group(1)
        record = json.loads(FIXTURE_060.read_text())
        record["source"]["item_key"] = re.search(r"item_key=(\S+)", prompt).group(1)
        record["source"]["pdf_sha256"] = re.search(r"pdf_sha256=(\S+)", prompt).group(1)
        record["source"]["model"] = MODEL
        out.write_text(json.dumps(record))
        lines = [_event("system", subtype="init", model=MODEL)]
        for i, (offset, limit) in enumerate(self.reads):
            args = {"file_path": given, **({"offset": offset} if offset else {}), **({"limit": limit} if limit else {})}
            lines.append(_event("assistant", message={"model": MODEL, "content": [
                {"type": "tool_use", "id": f"toolu_md{i}", "name": "Read", "input": args}]}))
        pdf = re.search(r'pdf="([^"]+)"', prompt)
        if pdf and self.pdf_pages:
            lines.append(_event("assistant", message={"model": MODEL, "content": [
                {"type": "tool_use", "id": "toolu_pdf", "name": "Read",
                 "input": {"file_path": pdf.group(1), "pages": self.pdf_pages}}]}))
        lines += [assistant(MODEL), result(str(out))]
        log_path.write_text("\n".join(lines) + "\n")
        return 0


def _run(cfg, fake, mode: str, lab: Path, skill: str, items=("K1", "K2", "K3"), dry=False):
    out = io.StringIO()
    code = run_experiment(cfg, RunOptions(name="alt", repeats=1, items=list(items), input=mode,
                                          skill_dir=lab / skill, dry_run=dry), extractor=fake, out=out)
    return code, out.getvalue()


def _manifest(cfg) -> List[Dict]:
    path = cfg.data_dir / "experiments" / "alt" / "manifest.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_frontmatter_is_the_docling_signature(tmp_path):
    assert frontmatter_key('---\nzotero_key: "AB12CD34"\n---\nbody') == "AB12CD34"
    assert frontmatter_key("---\nzotero_key: AB12CD34\n---\n") == "AB12CD34"
    assert frontmatter_key("# no frontmatter\nzotero_key: AB12CD34\n") is None
    path = tmp_path / "a.md"
    path.write_text('---\nzotero_key: "OTHER"\n---\n')
    item = {"item_key": "AB12CD34", "attachments": [{"content_type": "text/markdown", "link_mode": "imported_file",
                                                     "path": str(path)}]}
    assert find_markdown(item) is None                       # the frontmatter names another item


def test_md_mode_gives_the_markdown_and_no_pdf(env):
    tmp, cfg, lab = env
    fake = ModeSession()
    code, text = _run(cfg, fake, "md", lab, "md-paper-extract")
    assert code == 0, text
    assert f"K2 ({NO_MARKDOWN})" in text and f"K3 ({NO_MARKDOWN})" in text
    assert len(fake.prompts) == 1 and fake.prompts[0].startswith('/md-paper-extract "K1.md"')
    assert "K1.pdf" not in fake.folders[0] and "K1.md" in fake.folders[0]
    assert ".claude/skills/md-paper-extract/SKILL.md" in fake.folders[0]
    assert "pages=3" in fake.prompts[0]                      # the PDF's provenance stays in the invocation
    line = _manifest(cfg)[0]
    assert line["outcome"] == "ok" and line["input"] == "md" and line["arm"].startswith("md_claude-opus-5-5_high_")
    assert line["md_sha256"] and line["md_lines"] == LINES and line["skill_name"] == "md-paper-extract"
    assert (cfg.data_dir / "experiments" / "alt" / line["arm"] / "K1.1.json").exists()


def test_md_mode_fails_a_session_that_did_not_read_every_line(env):
    tmp, cfg, lab = env
    code, text = _run(cfg, ModeSession(reads=[(1, 3), (6, 1)]), "md", lab, "md-paper-extract", items=("K1",))
    line = _manifest(cfg)[0]
    assert line["outcome"] == "failed" and line["reason"].startswith("Markdown lines not read: 4-5, 7-8")


def test_mixed_mode_gives_both_and_records_the_pages_read(env):
    tmp, cfg, lab = env
    fake = ModeSession(reads=[(1, 4), (5, 10)], pdf_pages="2")
    code, text = _run(cfg, fake, "mixed", lab, "paper-extract-mixed", items=("K1",))
    assert code == 0, text
    assert re.match(r'/paper-extract-mixed "K1.md" pdf="K1.pdf" model_id=', fake.prompts[0])
    assert {"K1.pdf", "K1.md"} <= set(fake.folders[0])
    line = _manifest(cfg)[0]
    assert line["outcome"] == "ok" and line["input"] == "mixed" and line["pdf_pages_read"] == [2]


def test_pdf_mode_is_unchanged(env):
    tmp, cfg, lab = env
    out = io.StringIO()
    fake = FakeExtractor()
    assert run_experiment(cfg, RunOptions(name="alt", repeats=1, items=["K1"]), extractor=fake, out=out) == 0
    line = _manifest(cfg)[0]
    assert line["arm"] == "claude-opus-5-5_high" and line["input"] == "pdf" and "pdf_pages_read" not in line
    assert fake.calls[0][2].startswith('/paper-extract "K1.pdf" model_id=')


def test_dry_run_names_the_markdown_and_estimates(env):
    tmp, cfg, lab = env
    code, text = _run(cfg, ModeSession(), "mixed", lab, "paper-extract-mixed", dry=True)
    assert code == 0 and "DRY RUN" in text and "K1.md (" in text and "PDF 3 pages" in text
    assert "a PDF page 2500 tokens" in text and not (cfg.data_dir / "experiments" / "alt").exists()


def test_page_markers_are_counted_when_configured(env):
    tmp, cfg, lab = env
    _add_markdown(cfg, "K3", MD_TEXT.format(key="K3") + "<!-- page 1 -->\n<!-- page 2 -->\n", tmp)
    cfg = cfg.__class__(**{**cfg.__dict__, "docling_page_marker": r"<!-- page (\d+) -->"})
    code, text = _run(cfg, ModeSession(), "md", lab, "md-paper-extract", items=("K3",), dry=True)
    assert "2 page markers" in text


def test_docling_page_marker_needs_one_group(tmp_path, monkeypatch):
    base = (Path(__file__).parent.parent / "config.example.toml").read_text()
    path = tmp_path / "config.toml"
    path.write_text(base.replace('docling_page_marker = ""', "docling_page_marker = '<!-- page -->'"))
    with pytest.raises(ConfigError, match="one group"):
        load_config(path)


def test_old_manifest_lines_read_as_pdf(tmp_path):
    root = tmp_path / "exp"
    root.mkdir()
    (root / "manifest.jsonl").write_text(json.dumps({
        "arm": "claude-opus-5-5_high", "item_key": "K1", "repeat": 1, "model_requested": "claude-opus-5-5",
        "effort": "high", "skill_version": "0.6.1", "skill_hash": "x", "outcome": "failed"}) + "\n")
    _, arms, _, _ = load_runs(root)
    arm = arms["claude-opus-5-5_high"]
    assert arm.input == "pdf" and arm.pinned and arm.skill == "paper-extract"


def test_read_offsets_cover_lines():
    t = read_transcript("\n".join([
        _event("assistant", message={"model": MODEL, "content": [
            {"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": "/x/K.md", "offset": 3, "limit": 2}},
            {"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "/x/K.md"}}]}),
        _event("user", message={"content": [{"type": "tool_result", "tool_use_id": "b", "is_error": True}]})]))
    assert lines_covered(t, "K.md", 10) == {3, 4}            # the whole-file read errored: it covered nothing


def test_skill_name_reads_the_frontmatter(tmp_path):
    assert skill_name() == "paper-extract"
    (tmp_path / "SKILL.md").write_text("no frontmatter\n")
    with pytest.raises(Exception, match="no `name`"):
        skill_name(tmp_path / "SKILL.md")
    shutil.rmtree(tmp_path)
