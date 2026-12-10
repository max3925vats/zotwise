"""sha256_read, the shared-PDF hold after repair, and the
attachment gate before a session. No test runs claude: every extraction goes through FakeExtractor."""

import io
import sqlite3
from dataclasses import replace
from pathlib import Path

import pytest

from zotwise.checks.attachments import DOI_FOUND, TITLE_FOUND, TITLE_NOT_FOUND, UNREADABLE, Thresholds, \
    check_attachment
from zotwise.checks.pages import read_text
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.ingest.command import ingest_main
from zotwise.ingest.driver import Options, run_ingest
from zotwise.preflight import sha256
from zotwise.refs.run import Clients

from checks_fakes import mime_wrap, text_pdf
from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

T = Thresholds(title=80.0, min_chars=20, max_bad_share=0.3)
TITLE = "Modeling protein uptake on invented ion exchange media"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = replace(config(tmp_path), check_title_threshold=80.0, check_unreadable_min_chars=20,
                  check_unreadable_max_bad_share=0.3)
    return tmp_path, z, cfg


def _run(env, extractor, cfg=None, **opts):
    tmp, z, c = env
    out = io.StringIO()
    code = run_ingest(cfg or c, Options(**opts), fetch=z, extractor=extractor, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _db(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def _paper(title: str, body: str = "Abstract. We report binding capacities of several resins.") -> bytes:
    return text_pdf([f"Journal of Separations\n{title}\nA. Author, B. Author", body])


# The right-paper check on its own.

def test_doi_on_the_first_pages_is_found_even_when_broken_over_a_line():
    pdf = read_text(text_pdf(["Some title\nhttps://doi.org/10.5555/j.test.\n2020.461234", "body"]))
    result = check_attachment({"doi": "10.5555/J.TEST.2020.461234", "title": "Other"}, pdf, T)
    assert result.outcome == DOI_FOUND and not result.holds


def test_title_found_and_not_found():
    pdf = read_text(_paper(TITLE))
    assert check_attachment({"title": TITLE.upper()}, pdf, T).outcome == TITLE_FOUND
    wrong = check_attachment({"title": "Membrane fouling in tangential flow ultrafiltration of antibodies"}, pdf, T)
    assert wrong.outcome == TITLE_NOT_FOUND and wrong.holds and wrong.score < 80


def test_an_item_with_no_title_and_no_doi_on_the_pages_passes():
    result = check_attachment({"title": "", "doi": None}, read_text(_paper(TITLE)), T)
    assert result.outcome == "no_title" and not result.holds


def test_a_title_under_four_words_passes_as_too_short_unless_the_doi_decides():
    pdf = read_text(_paper(TITLE))
    for title in ("Layout", "Error bars", "Salience of things"):
        result = check_attachment({"title": title, "doi": None}, pdf, T)
        assert result.outcome == "title_too_short" and not result.holds and result.score is not None
    # Four words is long enough to be matched, and held when it is not on the pages.
    assert check_attachment({"title": "Error bars in experimental biology"}, pdf, T).outcome == TITLE_NOT_FOUND
    doi_pdf = read_text(text_pdf(["Layout\nhttps://doi.org/10.1/abc", "body " * 10]))
    assert check_attachment({"title": "Layout", "doi": "10.1/abc"}, doi_pdf, T).outcome == DOI_FOUND


def test_unreadable_first_pages_pass():
    pdf = read_text(text_pdf(["", "x"]))
    result = check_attachment({"title": "Anything at all here"}, pdf, T)
    assert result.outcome == UNREADABLE and not result.holds


# sha256_read and the shared-PDF hold after repair.

def test_wrapped_files_that_unwrap_to_one_pdf_are_both_held_shared(env):
    tmp, z, cfg = env
    pdf = _paper(TITLE)
    z.item("WRAPA001", title=TITLE, pdf=mime_wrap(pdf, b"----A"))
    z.item("WRAPB002", title=TITLE, pdf=mime_wrap(pdf, b"----B"))
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert code == 0 and fake.calls == []
    conn = _db(cfg)
    rows = {r["item_key"]: r for r in conn.execute("SELECT * FROM items")}
    assert rows["WRAPA001"]["sha256_zotero"] != rows["WRAPB002"]["sha256_zotero"]
    assert rows["WRAPA001"]["sha256_read"] == rows["WRAPB002"]["sha256_read"] == sha256(pdf.rstrip())
    assert rows["WRAPA001"]["ineligible_reason"] == rows["WRAPB002"]["ineligible_reason"] == "shared_pdf"
    assert st.get_meta(conn, "state_version") == str(st.STATE_VERSION)


def test_a_plain_file_has_its_own_hash_as_sha256_read(env):
    tmp, z, cfg = env
    z.item("PLAIN001", title=TITLE, pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    row = _db(cfg).execute("SELECT sha256_zotero, sha256_read FROM items").fetchone()
    assert row["sha256_read"] == row["sha256_zotero"]


def test_a_version_1_state_database_is_migrated_in_place(tmp_path):
    path = tmp_path / "state.sqlite"
    old = sqlite3.connect(path)
    old.executescript("CREATE TABLE items (item_key TEXT PRIMARY KEY, title TEXT); "
                      "INSERT INTO items VALUES ('OLDKEY01', 't');")
    old.close()
    conn = st.connect(path)
    assert st.has_column(conn, "items", "sha256_read")
    assert conn.execute("SELECT item_key FROM items").fetchone()[0] == "OLDKEY01"
    assert st.get_meta(conn, "state_version") == "2"


# The gate in an ingest run.

def test_a_wrong_pdf_is_held_and_spends_no_session(env):
    tmp, z, cfg = env
    z.item("WRONG001", title="Membrane fouling in tangential flow ultrafiltration of antibodies", pdf=_paper(TITLE))
    z.item("RIGHT002", title=TITLE, pdf=_paper(TITLE + " II"))
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert code == 0
    assert [a[2].split("item_key=")[1].split()[0] for a in fake.calls] == ["RIGHT002"]
    assert "wrong_pdf" in text and "Newly held by the attachment gate" in text
    conn = _db(cfg)
    hold = conn.execute("SELECT * FROM attachment_holds").fetchone()
    assert hold["item_key"] == "WRONG001" and hold["outcome"] == TITLE_NOT_FOUND
    # No session, so no extraction row and no failure counted.
    assert conn.execute("SELECT COUNT(*) FROM extractions WHERE item_key = 'WRONG001'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
    # The next run does not queue it, and both the report and `ingest status` list it.
    fake2 = FakeExtractor()
    code, text = _run(env, fake2)
    assert fake2.calls == [] and "Wrong-PDF holds: 1 (WRONG001)" in text


def test_ingest_status_lists_wrong_pdf_holds(env, monkeypatch, verbose):
    tmp, z, cfg = env
    z.item("WRONG001", title="Membrane fouling in tangential flow ultrafiltration of antibodies", pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    monkeypatch.setattr("zotwise.ingest.command.load_config", lambda: cfg)
    out = io.StringIO()
    ingest_main(["status"], out=out)
    assert "Wrong-PDF holds (attachment gate): 1\n  WRONG001 (title score" in out.getvalue()


def test_ingest_status_by_default_names_the_holds_on_one_line(env, monkeypatch):
    tmp, z, cfg = env
    z.item("WRONG001", title="Membrane fouling in tangential flow ultrafiltration of antibodies", pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    monkeypatch.setattr("zotwise.ingest.command.load_config", lambda: cfg)
    out = io.StringIO()
    ingest_main(["status"], out=out)
    assert "Wrong-PDF holds (attachment gate): 1 (WRONG001)\n" in out.getvalue()
    assert "Shared-PDF holds" not in out.getvalue()          # an empty section says nothing by default


def test_a_fixed_attachment_clears_the_hold_on_the_next_inventory(env):
    tmp, z, cfg = env
    title = "Membrane fouling in tangential flow ultrafiltration of antibodies"
    z.item("WRONG001", title=title, pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    # The right PDF is attached in Zotero: the same storage file, new bytes.
    (z.storage / "A0WRONG0" / "paper.pdf").write_bytes(_paper(title))
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert [a[2].split("item_key=")[1].split()[0] for a in fake.calls] == ["WRONG001"]
    assert _db(cfg).execute("SELECT COUNT(*) FROM attachment_holds").fetchone()[0] == 0


def test_the_gate_is_skipped_with_one_line_while_unset(env):
    tmp, z, cfg = env
    unset = replace(cfg, check_title_threshold=None)
    z.item("WRONG001", title="Membrane fouling in tangential flow ultrafiltration of antibodies", pdf=_paper(TITLE))
    fake = FakeExtractor()
    code, text = _run(env, fake, cfg=unset)
    assert len(fake.calls) == 1
    assert text.count("Attachment gate: title step skipped") == 1


def test_a_requeued_paper_keeps_its_wrong_pdf_hold_on_that_pdf(env):
    tmp, z, cfg = env
    title = "Membrane fouling in tangential flow ultrafiltration of antibodies"
    z.item("SWAP0001", title=title, pdf=_paper(title))
    _run(env, FakeExtractor())
    # The right PDF is replaced by another paper's: queued again as changed, then held by the gate.
    (z.storage / "A0SWAP00" / "paper.pdf").write_bytes(_paper(TITLE))
    code, text = _run(env, FakeExtractor())
    assert "Newly held by the attachment gate" in text
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert fake.calls == [] and "Wrong-PDF holds: 1 (SWAP0001)" in text


# `zotwise ingest release`: a false wrong_pdf hold costs one command.

WRONG_TITLE = "Membrane fouling in tangential flow ultrafiltration of antibodies"


def _release(cfg, monkeypatch, *keys: str) -> str:
    monkeypatch.setattr("zotwise.ingest.command.load_config", lambda: cfg)
    out = io.StringIO()
    assert ingest_main(["release", *keys], out=out) == 0
    return out.getvalue()


def test_a_release_clears_the_hold_and_survives_the_next_inventory(env, monkeypatch):
    tmp, z, cfg = env
    z.item("WRONG001", title=WRONG_TITLE, pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    text = _release(cfg, monkeypatch, "WRONG001", "NOHOLD01")
    assert "Released: WRONG001" in text and "No wrong-PDF hold: NOHOLD01" in text
    conn = _db(cfg)
    assert conn.execute("SELECT COUNT(*) FROM attachment_holds").fetchone()[0] == 0
    accepted = conn.execute("SELECT sha256_read FROM attachment_releases WHERE item_key = 'WRONG001'").fetchone()
    assert accepted[0] == sha256(_paper(TITLE))
    # The next run inventories the library again, keeps the release, and the gate passes the same file.
    fake = FakeExtractor()
    _run(env, fake)
    assert [a[2].split("item_key=")[1].split()[0] for a in fake.calls] == ["WRONG001"]
    conn = _db(cfg)
    assert conn.execute("SELECT COUNT(*) FROM attachment_holds").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM attachment_releases").fetchone()[0] == 1


def test_a_new_attachment_after_a_release_can_be_held_again(env, monkeypatch):
    tmp, z, cfg = env
    z.item("WRONG001", title=WRONG_TITLE, pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    _release(cfg, monkeypatch, "WRONG001")
    # Before the next run the attachment changes to yet another wrong PDF: the release lapses, the gate holds it.
    (z.storage / "A0WRONG0" / "paper.pdf").write_bytes(_paper(TITLE + " II"))
    fake = FakeExtractor()
    _, text = _run(env, fake)
    assert fake.calls == [] and "Newly held by the attachment gate" in text
    conn = _db(cfg)
    assert conn.execute("SELECT COUNT(*) FROM attachment_releases").fetchone()[0] == 0
    assert conn.execute("SELECT item_key FROM attachment_holds").fetchone()[0] == "WRONG001"


def test_ingest_status_lists_released_holds(env, monkeypatch, verbose):
    tmp, z, cfg = env
    z.item("WRONG001", title=WRONG_TITLE, pdf=_paper(TITLE))
    _run(env, FakeExtractor())
    _release(cfg, monkeypatch, "WRONG001")
    out = io.StringIO()
    ingest_main(["status"], out=out)
    assert "Wrong-PDF holds (attachment gate): 0\n" in out.getvalue()
    assert "Released wrong-PDF holds (gate passes this file): 1\n  WRONG001 (" in out.getvalue()


def test_the_approved_values_are_the_defaults(tmp_path):
    from zotwise.config import Config
    fields = Config.__dataclass_fields__
    assert fields["check_title_threshold"].default == 85.0
    assert fields["check_quote_threshold"].default == 80.0
    assert fields["check_unreadable_min_chars"].default == 200
    assert fields["check_unreadable_max_bad_share"].default == 0.05
    assert fields["check_suspect_rows"].default == 5
    assert fields["check_suspect_share"].default == 0.33
