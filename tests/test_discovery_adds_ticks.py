"""Ticked papers that must not be added, or not yet: a paper ticked twice in one run whose first add failed, and a
paper the store knows by no identifier. Fake local API, no network."""

import json
from pathlib import Path

from zotwise.discovery.adds import add_ticked
from zotwise.discovery.adds.run import Deps
from zotwise.discovery.adds.ticks import Tick
from zotwise.discovery.store import Candidate, upsert
from zotwise.zotero.localwrite import writer

from sunday_fakes import NOW, add, config, store
from test_discovery_adds import SID, TODAY, FakeCrossref, FakeZotero, _keychain, _line, _main, _note, _run


def _refusing_items(method, url, headers, body, timeout):
    """Zotero answers and makes the collection, but every item request fails."""
    if method == "GET":
        return 200, {"Zotero-Server-ID": SID}, "{}"
    if url.endswith("/collections"):
        return 200, {}, json.dumps({"successful": {"0": {"key": "COL"}}, "failed": {}})
    return 200, {}, json.dumps({"successful": {}, "failed": {"0": {"message": "refused"}}})


def test_a_second_tick_in_one_run_waits_when_the_first_add_fails(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    first = _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    second = _note(cfg, "2026-11-29 Discovery.md", [_line(cid)])
    result = _run(cfg, conn, _refusing_items)
    assert result.added == [] and result.already == 0 and result.waiting == 2
    assert "in Zotero" not in first.read_text() and "in Zotero" not in second.read_text()
    # Next run the first tick is added, and only then the second is marked.
    zot = FakeZotero()
    again = _run(cfg, conn, zot)
    assert again.added == ["Paper"] and again.already == 1 and again.waiting == 0
    assert "added to Zotero, 2026-12-13" in first.read_text() and "already in Zotero" in second.read_text()


def test_a_second_tick_in_one_run_waits_when_zotero_does_not_answer(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    first = _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    second = _note(cfg, "2026-11-29 Discovery.md", [_line(cid)])
    before = (first.read_text(), second.read_text())
    result = _run(cfg, conn, FakeZotero(answering=False))
    assert result.already == 0 and result.waiting == 2 and "does not answer" in result.why_waiting
    assert (first.read_text(), second.read_text()) == before


def test_a_second_tick_is_marked_once_the_first_add_succeeds(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    _note(cfg, "2026-11-22 Discovery.md", [_line(cid)])
    second = _note(cfg, "2026-11-29 Discovery.md", [_line(cid)])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert result.added == ["Paper"] and result.already == 1 and result.waiting == 0
    assert [t for t, _ in zot.created].count("items") == 1 and "already in Zotero" in second.read_text()


def _bare(conn, title="No identifier"):
    """A candidate the store knows by title only (a repository handle is not an identifier)."""
    return upsert(conn, Candidate(title, openalex_id="W123", authors=({"family": "Lee"},)), "journal", "d", "r",
                  NOW)


def test_a_paper_with_no_identifier_is_skipped_and_its_line_marked(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    bare, arx = _bare(conn), upsert(conn, Candidate("An arXiv paper", arxiv_id="2401.00001", is_preprint=True,
                                                    authors=({"family": "Lee"},)), "keyword", "q", "r", NOW)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(bare, "No identifier", doi="none"),
                                                  _line(arx, "An arXiv paper", doi="none")])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert result.added == ["An arXiv paper"] and result.no_identifier == ["No identifier"]
    assert [r["title"] for t, r in zot.created if t == "items"] == ["An arXiv paper"]
    assert f"<!-- cand_id: {bare} --> no identifier, not added" in note.read_text()
    assert "1 with no identifier, not added" in result.line()
    assert conn.execute("SELECT COUNT(*) FROM zotero_adds WHERE cand_id = ?", (bare,)).fetchone()[0] == 0
    # A marked line is handled: never read again.
    again = _run(cfg, conn, zot)
    assert again.no_identifier == [] and again.added == [] and note.read_text().count("no identifier") == 1


def test_the_dry_run_lists_papers_with_no_identifier_beside_those_it_would_add(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(_bare(conn), "No identifier", doi="none"),
                                                  _line(add(conn, "Paper", doi="10.9/p"))])
    conn.close()
    before = note.read_text()
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": [], "collections": []}))
    deps = Deps(send=FakeZotero(answering=False), runner=_keychain, crossref=FakeCrossref())
    code, text = _main(cfg, monkeypatch, ["add-ticked", "--dry-run"], deps)
    assert code == 0 and "would add: Paper" in text and "no identifier, not added: No identifier" in text
    assert "1 with no identifier, not added" in text and note.read_text() == before


def test_a_reading_list_skips_papers_with_no_identifier(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    bare, good = _bare(conn), add(conn, "Paper", doi="10.9/p")
    zot = FakeZotero()
    ticks = [Tick(bare, Path("list close"), -1), Tick(good, Path("list close"), -1)]
    result = add_ticked(cfg, conn, [], [], lambda: writer(zot, _keychain), FakeCrossref(), TODAY, ticks=ticks,
                        source="reading list close")
    assert result.added == ["Paper"] and result.no_identifier == ["No identifier"]


def test_zotero_not_answering_never_marks_a_line_unless_it_has_no_identifier(tmp_path):
    # A paper with no identifier needs nothing from Zotero, so its line is marked whatever Zotero does.
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, "2026-11-22 Discovery.md", [_line(_bare(conn), "No identifier", doi="none")])
    result = _run(cfg, conn, FakeZotero(answering=False))
    assert result.no_identifier == ["No identifier"] and "no identifier, not added" in note.read_text()
