"""`extract_input` in ingest, with the fake Zotero API and a fake
session that reads what its prompt names. `pdf` stays the default and its path is untouched; no test runs claude."""

import io
import json
import re
from pathlib import Path
from typing import Dict, List, Optional

import pytest
from pypdf import PdfReader

from zotwise.checks.pages import PdfText, make_page
from zotwise.checks.rows import Thresholds, check_paper, from_markdown
from zotwise.config import EXTRACT_INPUTS, ConfigError, load_config
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import input_items
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.input_modes import INPUT_MODES, MD_SKILLS_SCHEMA
from zotwise.ingest.page_choice import OVER_60, PageChoice
from zotwise.ingest.skill import SKILL_DIR
from zotwise.refs.run import Clients

from ingest_fakes import FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from test_experiment_inputs import MD_TEXT, ModeSession, _pdf

T = Thresholds(quote=80.0, title=80.0, min_chars=10, max_bad_share=0.05, suspect_rows=3, suspect_share=0.2)


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _markdown(z: FakeZotero, key: str) -> None:
    """A docling Markdown attachment of the item, with its `zotero_key` frontmatter."""
    att = f"M{key}"
    folder = z.storage / att
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{key}.md").write_text(MD_TEXT.format(key=key), encoding="utf-8")
    z.atts.append({"key": att, "links": {"enclosure": {"href": f"file://{folder}/{key}.md"}}, "data": {
        "key": att, "itemType": "attachment", "parentItem": key, "linkMode": "imported_file",
        "contentType": "text/markdown", "filename": f"{key}.md"}})


def _skill(tmp: Path, name: str) -> Path:
    folder = tmp / "lab" / name
    folder.mkdir(parents=True)
    text = (SKILL_DIR / "SKILL.md").read_text().replace("name: paper-extract\n", f"name: {name}\n", 1)
    (folder / "SKILL.md").write_text(text)
    return folder


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", pdf=_pdf(4))
    z.item("K2", pdf=_pdf(2))
    _markdown(z, "K1")          # K2 has no Markdown
    md, mixed = _skill(tmp_path, "md-paper-extract"), _skill(tmp_path, "paper-extract-mixed")
    return tmp_path, z, config(tmp_path), md, mixed


DRAFT_VERSION = "0.1.0"     # the lab drafts' own version line


class _Draft(ModeSession):
    """A Markdown draft writes its own version, 0.1.0, as the real drafts do; the pinned skill writes the fixture's."""

    def __call__(self, argv, cwd, log_path):
        code = super().__call__(argv, cwd, log_path)
        prompt = argv[2]
        if not prompt.startswith("/paper-extract "):
            out = cwd / re.search(r'out="([^"]+)"', prompt).group(1)
            record = json.loads(out.read_text())
            record["source"]["skill_version"] = DRAFT_VERSION
            out.write_text(json.dumps(record))
        return code


def _with(cfg, **kw):
    return cfg.__class__(**{**cfg.__dict__, **kw})


def _ingest(cfg, z, session, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(limit=2, **opts), fetch=z, extractor=session, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _record(cfg, key: str) -> Dict:
    return json.loads((cfg.out_dir / "0.6.1" / f"{key}.json").read_text())


def test_the_modes_are_the_same_names():
    assert EXTRACT_INPUTS == INPUT_MODES


def test_a_markdown_mode_needs_its_skill_folder(env):
    tmp, z, cfg, md, mixed = env
    code, text = _ingest(_with(cfg, extract_input="md"), z, ModeSession(), dry_run=True)
    assert code == 1 and "extract_md_skill_dir" in text
    code, text = _ingest(_with(cfg, extract_input="mixed", extract_mixed_skill_dir=tmp / "nowhere"), z,
                         ModeSession(), dry_run=True)
    assert code == 1 and "has no readable SKILL.md" in text


def test_config_reads_the_input_keys(tmp_path):
    base = (Path(__file__).parent.parent / "config.example.toml").read_text()
    path = tmp_path / "config.toml"
    path.write_text(base.replace('extract_input = "pdf"', 'extract_input = "md"')
                    .replace('extract_md_skill_dir = ""', 'extract_md_skill_dir = "lab/md"'))
    cfg = load_config(path)
    assert cfg.extract_input == "md" and cfg.extract_md_skill_dir == tmp_path / "lab" / "md"
    assert cfg.extract_mixed_skill_dir is None
    path.write_text(base.replace('extract_input = "pdf"', 'extract_input = "docx"'))
    with pytest.raises(ConfigError, match="extract_input"):
        load_config(path)


def test_the_default_is_pdf_and_writes_no_input(env):
    tmp, z, cfg, md, mixed = env
    assert cfg.extract_input == "pdf"
    session = ModeSession(pdf_pages=None)
    code, text = _ingest(cfg, z, session)
    assert code == 0 and "Input:" not in text
    assert all(re.match(r'/paper-extract "[^"]*\.pdf"', p) for p in session.prompts)
    assert not any(input_items.PAGES_ATTACHED_NOTE in p for p in session.prompts)
    assert "input" not in _record(cfg, "K1")["source"]


def test_md_mode_and_the_fallback_to_pdf(env):
    tmp, z, cfg, md, mixed = env
    session = _Draft()
    code, text = _ingest(_with(cfg, extract_input="md", extract_md_skill_dir=md), z, session)
    assert code == 0, text
    assert "Input: md (skill md-paper-extract" in text and "1 of 2 queued papers have a docling Markdown" in text
    by_key = {re.search(r"item_key=(\S+)", p).group(1): p for p in session.prompts}
    assert re.match(r'/md-paper-extract "[^"]*K1\.md"', by_key["K1"]) and 'pdf="' not in by_key["K1"]
    assert not any(input_items.PAGES_ATTACHED_NOTE in p for p in session.prompts)    # md and its pdf fallback
    # K2 has no Markdown: extracted as pdf with the pinned skill, not held, and said in the log
    assert re.match(r'/paper-extract "[^"]*K2\.pdf"', by_key["K2"])
    assert _record(cfg, "K1")["source"]["input"] == "md" and _record(cfg, "K2")["source"]["input"] == "pdf"
    # The draft's record renders by the schema it copies; the pdf fallback carries no schema_version
    assert _record(cfg, "K1")["source"]["skill_version"] == DRAFT_VERSION
    assert _record(cfg, "K1")["source"]["schema_version"] == MD_SKILLS_SCHEMA
    assert "schema_version" not in _record(cfg, "K2")["source"]
    log = next((cfg.data_dir / "logs" / "runs").glob("*.log")).read_text()
    assert "K2: extracted as pdf, not md: Markdown missing or unreadable" in log


class _Attached(_Draft):
    """Reads every page of the attached excerpt and cites excerpt position 1 in its first result row."""

    def __init__(self):
        super().__init__(pdf_pages="1-2")
        self.attached_pages: List[int] = []

    def __call__(self, argv, cwd, log_path):
        prompt = argv[2]
        pdf = re.search(r'pdf="([^"]+)"', prompt)
        if pdf:
            self.attached_pages.append(len(PdfReader(cwd / pdf.group(1)).pages))
        code = super().__call__(argv, cwd, log_path)
        out = cwd / re.search(r'out="([^"]+)"', prompt).group(1)
        record = json.loads(out.read_text())
        record["quantitative_results"][0]["evidence_location"] = "p. 3; PDF p. 1; Results"
        out.write_text(json.dumps(record))
        return code


def test_mixed_gets_only_the_chosen_pages(env, monkeypatch):
    tmp, z, cfg, md, mixed = env
    monkeypatch.setattr(input_items, "choose_pages", lambda data, a, b: PageChoice((3, 4), 4, 0, None))
    session = _Attached()
    code, text = _ingest(_with(cfg, extract_input="mixed", extract_mixed_skill_dir=mixed), z, session,
                         items=["K1"])
    assert code == 0, text
    assert session.attached_pages == [2]             # a 2-page excerpt, never the whole 4-page PDF
    assert "pages_attached=3,4" in session.prompts[0] and "pages=4" in session.prompts[0]
    assert input_items.PAGES_ATTACHED_NOTE in session.prompts[0]
    rec = _record(cfg, "K1")
    assert rec["source"]["input"] == "mixed" and rec["source"]["pages_attached"] == [3, 4]
    assert rec["source"]["skill_version"] == DRAFT_VERSION and rec["source"]["schema_version"] == MD_SKILLS_SCHEMA
    assert rec["quantitative_results"][0]["evidence_location"] == "p. 3; PDF p. 3; Results"
    assert len(rec["source"]["pdf_sha256"]) == 64     # the whole PDF's hash, as given
    log = (cfg.data_dir / "logs" / "0.6.1" / "K1.log").read_text().splitlines()
    mapped = json.loads(log[-1])["pages_mapped"]
    assert mapped["changes"][0]["from"] == "p. 3; PDF p. 1; Results"


def test_mixed_must_read_every_attached_page(env, monkeypatch):
    tmp, z, cfg, md, mixed = env
    monkeypatch.setattr(input_items, "choose_pages", lambda data, a, b: PageChoice((2, 3, 4), 4, 0, None))
    session = _Attached()                              # reads pages 1-2 of a 3-page excerpt
    code, text = _ingest(_with(cfg, extract_input="mixed", extract_mixed_skill_dir=mixed), z, session,
                         items=["K1"])
    assert "pages not read: 3" in text


def test_mixed_over_60_percent_is_extracted_as_pdf(env, monkeypatch):
    tmp, z, cfg, md, mixed = env
    monkeypatch.setattr(input_items, "choose_pages", lambda data, a, b: PageChoice((1, 2, 3), 4, 0, OVER_60))
    session = ModeSession(pdf_pages=None)
    code, text = _ingest(_with(cfg, extract_input="mixed", extract_mixed_skill_dir=mixed), z, session,
                         items=["K1"])
    assert code == 0, text
    assert re.match(r'/paper-extract "[^"]*K1\.pdf"', session.prompts[0])
    assert _record(cfg, "K1")["source"]["input"] == "pdf"
    log = next((cfg.data_dir / "logs" / "runs").glob("*.log")).read_text()
    assert "K1: extracted as pdf, not mixed: 3 of 4 pages (75%): left out (over_60)" in log


def _paper(*texts: str) -> PdfText:
    return PdfText(sha256_read="x", pages=[make_page(i + 1, t) for i, t in enumerate(texts)])


def test_a_markdown_record_row_without_a_page_is_searched_over_the_whole_pdf():
    pdf = _paper("an introduction with enough words here", "the measured capacity was 42 mg/mL at pH 7 overall")
    row = {"value": "42", "units": "mg/mL", "evidence_location": "Results",
           "evidence_quote": "the measured capacity was 42 mg/mL at pH 7"}
    item: Dict = {"item_key": "K1", "title": "x"}

    def outcome(source: Optional[Dict]) -> str:
        record = {"source": source or {}, "quantitative_results": [row]}
        return [r.outcome for r in check_paper(item, record, pdf, T).rows][0]

    assert outcome({"input": "md"}) == "found" and outcome({"input": "mixed"}) == "found"
    assert outcome(None) == "no_page" and outcome({"input": "pdf"}) == "no_page"   # PDF records as before
    assert from_markdown({"source": {"input": "md"}}) and not from_markdown({"source": {}})
