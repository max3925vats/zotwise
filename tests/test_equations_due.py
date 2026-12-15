"""Which null equations are due, the batches, and a session's inputs.
No test runs claude or pdftoppm."""

from pathlib import Path

import pytest

from zotwise.equations.due import Due, Equation, page_of, plan
from zotwise.equations.inputs import MAX_EQUATIONS, MAX_PAGES, batches, write_batch
from zotwise.equations.store import Fill, Provenance, connect, mark_refused, write_fill

from equations_fakes import EXTRACTED_AT, FakeRenderer, add_item, environment, equation, rows, write_record

PROV = Provenance("run1", "claude-opus-5-5", "high", "hash")


@pytest.fixture()
def env(tmp_path: Path):
    cfg, _ = environment(tmp_path)
    return cfg


def _store(cfg, key: str, position: int, status: str = "transcribed", extracted_at: str = EXTRACTED_AT) -> None:
    conn = connect(cfg.equations_path)
    try:
        write_fill(conn, Fill(key, position, extracted_at, status, "", "Eq. 1", 3, 150,
                              "x" if status == "transcribed" else None, "high" if status == "transcribed" else None,
                              (), None if status == "transcribed" else "why"), PROV)
        conn.commit()
    finally:
        conn.close()


def _ids(dues) -> list:
    return [d.eq.id if hasattr(d, "eq") else d.id for d in dues]


def test_page_of_reads_the_pdf_page():
    assert page_of("p. 147; PDF p. 2; 2.1. Transport-dispersive model") == 2
    assert page_of("PDF p. 5; 2.2 Density") == 5
    assert page_of("p. 3; Section 2") is None and page_of(None) is None


def test_null_with_page_is_due_and_the_rest_are_sorted_out(env):
    write_record(env, "AAAA0001", [equation("(1)"), equation("(2)", "x = 1"), equation(None, page=None)])
    write_record(env, "BBBB0002", [equation("(1)")])                 # no attachment in state: no PDF
    write_record(env, "CCCC0003", [equation("(1)")])                 # two PDFs: no PDF
    add_item(env, "AAAA0001")
    add_item(env, "CCCC0003", pdfs=2)
    p = plan(env, "claude-opus-5-5")
    assert _ids(p.due) == ["AAAA0001#1"]
    assert [e.id for e in p.nulls] == ["AAAA0001#1", "AAAA0001#3", "BBBB0002#1", "CCCC0003#1"]
    assert [e.id for e in p.no_page] == ["AAAA0001#3"]
    assert [e.id for e in p.no_pdf] == ["BBBB0002#1", "CCCC0003#1"]
    eq = p.due[0].eq
    assert (eq.label, eq.numbered, eq.page, eq.extracted_at) == ("Eq. 1", True, 3, EXTRACTED_AT)


def test_without_a_snapshot_nothing_is_due_until_it_is_back(env):
    write_record(env, "AAAA0001", [equation("(1)")])
    add_item(env, "AAAA0001")
    inventory = env.zotero_out_dir / "inventory.json"
    saved = inventory.read_text()
    inventory.unlink()
    p = plan(env, "claude-opus-5-5")
    assert p.due == [] and [e.id for e in p.no_pdf] == ["AAAA0001#1"]
    assert "inventory.json" in p.no_snapshot
    inventory.write_text(saved)
    p = plan(env, "claude-opus-5-5")
    assert _ids(p.due) == ["AAAA0001#1"] and p.no_snapshot == ""


def test_stored_stale_and_extraction_now_has_an_expression(env):
    write_record(env, "AAAA0001", [equation("(1)"), equation("(2)")])
    add_item(env, "AAAA0001")
    _store(env, "AAAA0001", 1)
    _store(env, "AAAA0001", 2, extracted_at="2026-01-01T00:00:00Z")       # from an earlier extraction: stale
    p = plan(env, "claude-opus-5-5")
    assert [e.id for e in p.stored] == ["AAAA0001#1"] and _ids(p.due) == ["AAAA0001#2"]
    # A re-extraction that now has the expression: no longer null, so neither due nor stored.
    write_record(env, "AAAA0001", [equation("(1)", "a = b"), equation("(2)")], extracted_at="2026-11-20T00:00:00Z")
    p = plan(env, "claude-opus-5-5")
    assert [e.id for e in p.nulls] == ["AAAA0001#2"] and _ids(p.due) == ["AAAA0001#2"] and p.stored == []


def test_newest_version_folder_is_the_corpus(env):
    write_record(env, "AAAA0001", [equation("(1)")], version="0.5.2")
    write_record(env, "AAAA0001", [equation("(1)", "y = 2")], version="0.6.0")
    add_item(env, "AAAA0001")
    assert plan(env, "claude-opus-5-5").nulls == []


def test_refused_on_the_model_is_held_but_not_on_another_or_when_named(env):
    write_record(env, "AAAA0001", [equation("(1)")])
    add_item(env, "AAAA0001")
    conn = connect(env.equations_path)
    mark_refused(conn, [("AAAA0001", 1, EXTRACTED_AT, "Eq. 1")], "claude-opus-5-5", "run1")
    conn.commit()
    conn.close()
    p = plan(env, "claude-opus-5-5")
    assert p.due == [] and _ids(p.held) == ["AAAA0001#1"]
    assert _ids(plan(env, "claude-opus-5").due) == ["AAAA0001#1"]
    assert _ids(plan(env, "claude-opus-5-5", keys=["AAAA0001"]).due) == ["AAAA0001#1"]


def test_redo_makes_named_non_transcribed_answers_due(env):
    write_record(env, "AAAA0001", [equation("(1)"), equation("(2)")])
    add_item(env, "AAAA0001")
    _store(env, "AAAA0001", 1, "ambiguous")
    _store(env, "AAAA0001", 2)
    assert plan(env, "claude-opus-5-5", keys=["AAAA0001"]).due == []
    assert _ids(plan(env, "claude-opus-5-5", keys=["AAAA0001"], redo=True).due) == ["AAAA0001#1"]


def _due(key: str, position: int, page: int) -> Due:
    return Due(Equation(key, position, f"Eq. {position}", True, EXTRACTED_AT, page), Path(f"/z/{key}.pdf"))


def test_batches_group_items_in_key_order_within_both_limits():
    due = [_due("BBBB0002", 1, 1), _due("AAAA0001", 2, 2), _due("AAAA0001", 1, 1)]
    assert [[d.eq.id for d in g] for g in batches(due)] == [["AAAA0001#1", "AAAA0001#2", "BBBB0002#1"]]
    # 13 items of one page each: the 13th page starts a second session; no item is split.
    many = [_due(f"K{i:07d}", 1, 1) for i in range(13)]
    assert [len(g) for g in batches(many)] == [MAX_PAGES, 1]
    # 41 equations on one page of one item: the item alone exceeds a limit, so it is split.
    one = [_due("AAAA0001", i, 1) for i in range(1, 42)]
    assert [len(g) for g in batches(one)] == [MAX_EQUATIONS, 1]
    # Two items of 30 equations: together over 40, so they go to separate sessions, unsplit.
    two = [_due("AAAA0001", i, 1) for i in range(1, 31)] + [_due("BBBB0002", i, 1) for i in range(1, 31)]
    assert [sorted({d.eq.item_key for d in g}) for g in batches(two)] == [["AAAA0001"], ["BBBB0002"]]
    # One item over 12 pages is cut at the page limit.
    pages = [_due("AAAA0001", i, i) for i in range(1, 15)]
    assert [len(g) for g in batches(pages)] == [MAX_PAGES, 2]


def test_inputs_render_each_page_once_and_write_the_tsv(env, tmp_path):
    write_record(env, "AAAA0001", [equation("(3a)", symbols=(("k", "rate\tconstant"), ("c", ""))),
                                   equation(None, defines="the balance"), equation("(4)", page=5)])
    add_item(env, "AAAA0001")
    p = plan(env, "claude-opus-5-5")
    fake = FakeRenderer()
    written = write_batch(tmp_path / "batch", p.due, fake)
    assert fake.calls == [("AAAAA0001", 3), ("AAAAA0001", 5)]
    assert sorted(x.name for x in (tmp_path / "batch" / "pages").iterdir()) == ["AAAA0001_p3.png", "AAAA0001_p5.png"]
    assert rows(tmp_path / "batch") == [
        ["AAAA0001#1", "Eq. 3a", "AAAA0001_p3.png", "the rate", "k: rate constant | c"],
        ["AAAA0001#2", "", "AAAA0001_p3.png", "the balance", "k: rate constant"],
        ["AAAA0001#3", "Eq. 4", "AAAA0001_p5.png", "the rate", "k: rate constant"]]
    assert written.pages == 2 and written.page_failed == []


def test_a_page_that_does_not_render_leaves_its_equations_out(env, tmp_path):
    write_record(env, "AAAA0001", [equation("(1)"), equation("(2)", page=99)])
    add_item(env, "AAAA0001")
    written = write_batch(tmp_path / "batch", plan(env, "claude-opus-5-5").due, FakeRenderer(fail=[99]))
    assert [d.eq.id for d in written.given] == ["AAAA0001#1"]
    assert [(d.eq.id, "Wrong page range" in why) for d, why in written.page_failed] == [("AAAA0001#2", True)]
    assert [r[0] for r in rows(tmp_path / "batch")] == ["AAAA0001#1"]


def test_pdftoppm_command_and_a_missing_tool_is_said(tmp_path, monkeypatch):
    import subprocess
    from zotwise.equations import pages
    seen = []

    def fake_run(argv, **kw):
        seen.append(argv)
        Path(argv[-1] + "-03.png").write_bytes(b"png")      # pdftoppm pads the page number
        return subprocess.CompletedProcess(argv, 0, "", "")
    monkeypatch.setattr(pages.subprocess, "run", fake_run)
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 x")
    pages.pdftoppm_renderer(Path("/opt/homebrew/bin/pdftoppm"))(pdf, 3, tmp_path / "out" / "K_p3.png")
    assert seen[0][:8] == ["/opt/homebrew/bin/pdftoppm", "-r", "150", "-f", "3", "-l", "3", "-png"]
    assert seen[0][8].endswith("source.pdf") and (tmp_path / "out" / "K_p3.png").read_bytes() == b"png"
    monkeypatch.setattr(pages.shutil, "which", lambda name: None)
    monkeypatch.setattr(pages, "SEARCH_DIRS", (str(tmp_path / "nowhere"),))
    with pytest.raises(pages.ToolMissing, match="brew install poppler"):
        pages.find_pdftoppm()


def test_an_unreadable_attachment_folder_counts_as_no_pdf(tmp_path, monkeypatch):
    from zotwise.equations.due import pdf_for
    folder = tmp_path / "ATT1"
    folder.mkdir()
    real = Path.iterdir

    def refuse(self):
        if self == folder:
            raise PermissionError(13, "Permission denied", str(self))
        return real(self)

    monkeypatch.setattr(Path, "iterdir", refuse)
    assert pdf_for(tmp_path, "ATT1") is None
