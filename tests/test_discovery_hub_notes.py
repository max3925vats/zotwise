"""The hub notes of Backlog/ and Backfill/: which files they are, their ticks, the one-time box pass and the index."""

import io
import json
import logging
from datetime import date, datetime, timedelta, timezone

import pytest

from zotwise.conceptmap.model import Area, ConceptMap, Group
from zotwise.conceptmap.store import save
from zotwise.discovery import backlog_index, command, sunday
from zotwise.discovery.adds.run import Deps
from zotwise.discovery.adds.ticks import read_ticks
from zotwise.discovery.backlog.boxes import OLD_HOW, add_boxes
from zotwise.discovery.backlog.notes import HOW, insert_items, write_backlog_notes
from zotwise.discovery.backlog_index import END, START, refresh_indexes, write_index
from zotwise.discovery.hub_notes import hub_notes
from zotwise.discovery.pastnotes import update_past_notes

from sunday_fakes import NOW, add, config, item, show, store
from test_discovery_adds import TODAY, FakeCrossref, FakeZotero, _keychain, _main, _note, _run

HIC, IEX = "Hydrophobic interaction chromatography", "Ion exchange"


def _paper(cid, title="Paper", mark="[ ] ", extra="", doi=None):
    """A paper's line as a hub note has it; its DOI is 10.9/p<cid> unless given ("" for a paper with none)."""
    doi = f"10.9/p{cid}" if doi is None else doi
    link = f"[doi.org/{doi}](https://doi.org/{doi})" if doi else "No DOI."
    return f"- {mark}**{title}** (J, 2026). Lee et al. {link} <!-- cand_id: {cid} -->{extra}\n  Why: x."


def _hub(cfg, hub, lines, folder="Backlog", how=HOW, added=(), name=None):
    path = cfg.vault_root / cfg.discovery_dir / folder / f"{name or hub}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(["---", "type: discovery-backlog", f"hub: {json.dumps(hub)}", "created: 2026-12-10", "---",
                               f"# {folder}: {hub}", "", f"Papers from the backlog. {how}", "", "## 2026", "", *lines, ""]
                              + (["## Added to library", "", *added, ""] if added else [])), encoding="utf-8")
    return path


def _root(cfg):
    return cfg.vault_root / cfg.discovery_dir


def _cli(cfg, monkeypatch, argv):
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": [], "collections": []}')
    out = io.StringIO()
    code = command.discovery_main(argv, out)
    return code, out.getvalue()


# ---------- which notes they are ----------

def test_hub_notes_leave_out_calibration_and_published_versions(tmp_path):
    cfg = config(tmp_path)
    assert hub_notes(_root(cfg)) == []                                  # no folder at all
    keep = [_hub(cfg, HIC, []), _hub(cfg, "Other", []), _hub(cfg, IEX, [], folder="Backfill")]
    for name in ("Calibration 2026-11-30", "Published versions of library preprints"):
        _hub(cfg, name, [_paper(1, mark="[x] ")])
    (_root(cfg) / "Backlog" / ".hidden.md").write_text("x")
    (_root(cfg) / "Backlog" / "data.csv").write_text("x")
    assert hub_notes(_root(cfg)) == keep
    assert hub_notes(_root(cfg), ("Backfill",)) == keep[2:]
    assert read_ticks(_root(cfg)) == []


# ---------- ticks ----------

def test_a_paper_ticked_in_a_hub_note_is_added_and_its_line_marked_once(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    note = _hub(cfg, HIC, [_paper(cid, mark="[x] ", doi="10.9/p")])
    zot = FakeZotero()
    assert _run(cfg, conn, zot).added == ["Paper"]
    assert f"<!-- cand_id: {cid} --> added to Zotero, 2026-12-13" in note.read_text()
    row = conn.execute("SELECT note_file FROM zotero_adds WHERE cand_id = ?", (cid,)).fetchone()
    assert row[0] == f"{cfg.discovery_dir}/Backlog/{HIC}.md"
    before = note.read_text()
    again = _run(cfg, conn, zot)
    assert (again.added, again.already) == ([], 0) and note.read_text() == before


def test_a_paper_ticked_in_a_hub_note_and_a_weekly_note_is_added_once(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    hub = _hub(cfg, HIC, [_paper(cid, mark="[X] ", doi="10.9/p")], folder="Backfill")
    weekly = _note(cfg, "2026-11-22 Discovery.md", [_paper(cid, mark="[x] ", doi="10.9/p")])
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert (result.added, result.already) == (["Paper"], 1)
    assert [t for t, _ in zot.created].count("items") == 1
    assert "added to Zotero" in weekly.read_text() and "already in Zotero" in hub.read_text()


def test_a_tick_with_no_identifier_is_marked_so_in_a_hub_note(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _hub(cfg, HIC, [_paper(add(conn, "Bare"), mark="[x] ", doi="")])
    assert _run(cfg, conn, FakeZotero()).no_identifier == ["Bare"]
    assert "no identifier, not added" in note.read_text()


def test_a_saved_paper_with_a_box_still_moves_to_added_to_library(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    ticked, saved, left = (add(conn, t, doi=f"10.9/p{i}") for i, t in enumerate("ABC", 1))
    assert (ticked, saved, left) == (1, 2, 3)
    note = _hub(cfg, HIC, [_paper(1, "A", "[x] ", " added to Zotero, 2026-12-13"), _paper(2, "B"), _paper(3, "C")])
    for cid in (1, 2):
        show(conn, cid, 3, "backlog", f"10.9/p{cid}", f"{cfg.discovery_dir}/Backlog/{HIC}.md")
        conn.execute("INSERT INTO labels VALUES (?, 'pos', 1, 'zotero_save', 't')", (cid,))
    stats = update_past_notes(conn, cfg.vault_root, {"10.9/p1": date(2026, 12, 14), "10.9/p2": date(2026, 12, 15)},
                              date(2026, 12, 16))
    above, below = note.read_text().split("## Added to library")
    assert stats.moved == 2 and "**C**" in above and "**A**" not in above
    assert "- [x] **A**" in below and "- [ ] **B**" in below and "(added 2026-12-15)" in below


def test_a_line_added_to_an_old_note_gets_a_box_and_the_old_lines_stay():
    old = f"# Backlog: H\n\nPapers. {OLD_HOW}\n\n## 2026\n\n{_paper(1, mark='')}\n"
    out = insert_items(old, {"2026": [_paper(2)]})
    assert "- **Paper**" in out and "- [ ] **Paper**" in out and OLD_HOW in out


# ---------- the one-time pass ----------

def test_only_the_bullet_of_a_plain_tagged_line_changes():
    mine = _paper(1, mark="", extra=" ask Lee about the resin  ")
    text = "\n".join([f"Papers. {OLD_HOW}", "", "## 2026", "", mine, _paper(2, mark="[x] "), _paper(3, mark="[ ] "),
                      "- my own list line", "a hand line", "", "## Added to library", "", _paper(4, mark="")])
    got = add_boxes(text, {f"10.9/p{i}" for i in range(1, 5)})
    assert got.text == text.replace(mine, "- [ ] " + mine[2:]).replace(OLD_HOW, HOW)
    assert (got.boxes, got.opening, got.left) == (1, True, 0)
    again = add_boxes(got.text, {"10.9/p1"})
    assert again.text == got.text and (again.boxes, again.opening) == (0, False)


def test_lines_whose_tag_or_bullet_was_taken_off_are_left_and_counted():
    no_tag = "- **One** [doi.org/10.9/A1](https://doi.org/10.9/A1)"
    no_bullet = "**Two** [doi.org/10.9/a2](https://doi.org/10.9/a2) <!-- cand_id: 2 -->"
    other = "- see also [doi.org/10.9/zz](https://doi.org/10.9/zz)"           # not a paper this note listed
    quoted = "read with [doi.org/10.9/p3](https://doi.org/10.9/p3)"           # its own line is still there
    text = "\n".join(["## 2026", no_tag, no_bullet, other, quoted, _paper(3, mark="")])
    got = add_boxes(text, {"10.9/a1", "10.9/a2", "10.9/p3"})
    assert got.boxes == 1 and got.left == 2
    for line in (no_tag, no_bullet, other, quoted):
        assert line in got.text.split("\n")


def test_an_edited_opening_sentence_stays():
    text = f"Papers. {OLD_HOW.replace('Click', 'I click')}\n\n## 2026\n\n{_paper(1, mark='')}"
    got = add_boxes(text, set())
    assert not got.opening and "I click a DOI link" in got.text and got.boxes == 1


def _old_library(cfg):
    conn = store(cfg)
    for i in range(1, 4):
        cid = add(conn, f"P{i}", doi=f"10.9/p{i}")
        show(conn, cid, 3, "backlog", f"10.9/p{i}", f"{cfg.discovery_dir}/Backlog/{HIC if i < 3 else IEX}.md")
    conn.close()
    hic = _hub(cfg, HIC, [_paper(1, mark=""), "- **P2** [doi.org/10.9/p2](https://doi.org/10.9/p2)"], how=OLD_HOW)
    iex = _hub(cfg, IEX, [_paper(3, mark="")], how=OLD_HOW)
    done = _hub(cfg, "Membranes", [_paper(9)])
    published = _hub(cfg, "Published versions of library preprints", [_paper(8, mark="")], how=OLD_HOW)
    return hic, iex, done, published


def _tree(folder):
    return {p: p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_the_dry_run_gives_the_counts_per_note_and_writes_nothing(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    _old_library(cfg)
    db = {p: v for p, v in _tree(cfg.data_dir).items() if ".sqlite" in p.name}
    before = _tree(cfg.vault_root)
    code, text = _cli(cfg, monkeypatch, ["backlog", "notes", "--add-boxes", "-n"])
    assert code == 0 and f"{HIC}: 1 box, 1 left without one" in text and f"{IEX}: 1 box" in text
    assert "2 papers would get a box, in 2 of 3 notes; opening text to update in 2" in text
    assert _tree(cfg.vault_root) == before and not (cfg.data_dir / "discovery" / "note-backups").exists()
    assert {p: v for p, v in _tree(cfg.data_dir).items() if p in db} == db


def test_the_pass_copies_the_notes_first_and_a_second_pass_changes_nothing(tmp_path, monkeypatch):
    from zotwise.discovery.backlog import boxes
    cfg = config(tmp_path)
    hic, iex, done, published = _old_library(cfg)
    before = {p: p.read_bytes() for p in (hic, iex, done, published)}
    backups = cfg.data_dir / "discovery" / "note-backups"
    real, seen = boxes.write_atomic, []

    def write(path, text):
        # Both notes are copied, as they were, before the first is written.
        seen.append({p.name: p.read_bytes() for p in backups.rglob("*.md")})
        real(path, text)
    monkeypatch.setattr(boxes, "write_atomic", write)
    code, text = _cli(cfg, monkeypatch, ["backlog", "notes", "--add-boxes"])
    assert code == 0 and "2 papers got a box, in 2 of 3 notes" in text and "note-backups" in text
    assert "1 listed paper has no box" in text
    assert seen == [{hic.name: before[hic], iex.name: before[iex]}] * 2
    assert HOW in hic.read_text() and OLD_HOW not in hic.read_text()
    assert done.read_bytes() == before[done] and published.read_bytes() == before[published]
    assert "2 unticked papers" not in (_root(cfg) / "Backlog.md").read_text()     # 2 boxed, and Membranes' one
    assert "3 unticked papers" in (_root(cfg) / "Backlog.md").read_text()
    after = _tree(cfg.vault_root)
    code, text = _cli(cfg, monkeypatch, ["backlog", "notes", "--add-boxes"])
    assert code == 0 and "0 papers got a box, in 0 of 3 notes" in text
    assert _tree(cfg.vault_root) == after and len(list(backups.iterdir())) == 1


def test_the_pass_works_on_backfill_notes_alone_when_asked_there(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    store(cfg).close()
    backlog = _hub(cfg, HIC, [_paper(1, mark="")])
    backfill = _hub(cfg, HIC, [_paper(2, mark="")], folder="Backfill")
    code, text = _cli(cfg, monkeypatch, ["backfill", "notes", "--add-boxes"])
    assert code == 0 and "Backfill notes: 1 paper got a box" in text
    assert "- [ ] " in backfill.read_text() and "- [ ] " not in backlog.read_text()
    assert (_root(cfg) / "Backfill.md").exists() and not (_root(cfg) / "Backlog.md").exists()


def test_the_pass_stops_at_a_held_discovery_lock(tmp_path, monkeypatch):
    from zotwise.lock import DISCOVERY, locks
    cfg = config(tmp_path)
    hic, *_ = _old_library(cfg)
    before = hic.read_bytes()
    with locks(cfg.data_dir, (DISCOVERY,), "another run", lambda m: None):
        assert _cli(cfg, monkeypatch, ["backlog", "notes", "--add-boxes"])[0] == 5
        assert _cli(cfg, monkeypatch, ["backlog", "notes", "--add-boxes", "-n"])[0] == 0
    assert hic.read_bytes() == before


@pytest.mark.parametrize("argv", [["backlog", "notes", "-n"], ["backlog", "rank", "--no-enrich", "-n"],
                                  ["backfill", "notes", "-n"], ["backlog", "link", "--add-boxes"],
                                  ["backfill", "rank", "--add-boxes", "-n"]])
def test_the_flags_are_refused_where_they_mean_nothing(tmp_path, monkeypatch, argv):
    cfg = config(tmp_path)
    store(cfg).close()
    assert _cli(cfg, monkeypatch, argv)[0] == 2


# ---------- the index ----------

def _index(cfg, folder="Backlog"):
    return (_root(cfg) / f"{folder}.md").read_text()


def _map(cfg):
    save(cfg.map_path, ConceptMap(
        areas=(Area("mem", "Membranes and filtration"), Area("sep", "Separations")),
        groups=(Group(id="g-a", name="Modes", area="sep"), Group(id="g-b", name="Flow", area="mem"),
                Group(id="g-c", name="More modes", area="sep")),
        hubs={"ion exchange": ("g-a",), HIC.lower(): ("g-c",), "ultrafiltration": ("g-b",)}))


def test_each_kind_of_line_is_counted_as_it_should(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    ids = [add(conn, f"P{i}", doi=f"10.9/p{i}") for i in range(1, 9)]
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = 5")
    _hub(cfg, HIC, [_paper(1), _paper(2), _paper(3, mark="[x] "), _paper(5),
                    _paper(4, mark="[x] ", extra=" added to Zotero, 2026-12-13"),
                    _paper(6, mark="[x] ", extra=" no identifier, not added")], added=[_paper(7)])
    _hub(cfg, IEX, [_paper(5)])
    assert len(ids) == 8
    refresh_indexes(cfg, conn, NOW)
    text = _index(cfg)
    assert "2 unticked papers and 1 ticked and waiting to be added, in 1 hub note." in text
    assert f"- [[{cfg.discovery_dir}/Backlog/{HIC}|{HIC}]]: 2 unticked, 1 ticked and waiting" in text
    assert IEX not in text and "1 hub note has nothing left." in text
    assert "Counted 2026-" in text and "`zotwise discovery add-ticked`" in text
    assert not (_root(cfg) / "Backfill.md").exists()


def test_hubs_stand_by_area_in_map_order_most_unticked_first_and_other_last(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _map(cfg)
    n = iter(range(1, 100))
    for hub, count in ((IEX, 1), (HIC, 3), ("Ultrafiltration", 1), ("Other", 9), ("Not mapped", 2)):
        _hub(cfg, hub, [_paper(next(n)) for _ in range(count)])
    refresh_indexes(cfg, conn, NOW)
    got = [x.split("|")[1].split("]]")[0] if x.startswith("- ") else x
           for x in _index(cfg).split("\n") if x.startswith(("- ", "## "))]
    assert got == ["## Membranes and filtration", "Ultrafiltration", "## Separations", HIC, IEX,
                   "## Not in the concept map", "Not mapped", "Other"]


def test_with_no_map_there_is_one_list(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _hub(cfg, "Other", [_paper(1), _paper(2)])
    _hub(cfg, "A/B tests", [_paper(3)], name="a-b-tests")        # named by its properties, linked by its file
    refresh_indexes(cfg, conn, NOW)
    text = _index(cfg)
    assert "## " not in text
    assert text.index("Backlog/a-b-tests|A/B tests]]") < text.index("Backlog/Other|Other]]")


def test_papers_with_no_box_yet_are_said_apart_never_as_nothing_left(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _hub(cfg, HIC, [_paper(1, mark=""), _paper(2, mark="")])
    refresh_indexes(cfg, conn, NOW)
    text = _index(cfg)
    assert "2 papers in 1 hub note still listed without a box" in text and "--add-boxes" in text
    assert "0 unticked papers" in text and "nothing left" not in text


def test_it_is_rewritten_only_when_a_count_changed_and_keeps_the_text_around_it(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _hub(cfg, HIC, [_paper(1), _paper(2)])
    refresh_indexes(cfg, conn, NOW)
    path = _root(cfg) / "Backlog.md"
    path.write_text("My plan: HIC first.\n\n" + path.read_text() + "\nBelow is mine too.\n")
    before = path.read_bytes()
    assert write_index(cfg, conn, "Backlog", NOW + timedelta(days=2)) is False and path.read_bytes() == before
    note.write_text(note.read_text().replace("- [ ] ", "- [x] ", 1))
    assert write_index(cfg, conn, "Backlog", NOW + timedelta(days=2)) is True
    text = path.read_text()
    assert text.startswith("My plan: HIC first.\n\n" + START) and text.endswith(END + "\n\nBelow is mine too.\n")
    assert "1 unticked paper and 1 ticked and waiting" in text and text.count(START) == 1


def test_a_note_without_the_markers_keeps_its_text(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    _hub(cfg, HIC, [_paper(1)])
    (_root(cfg) / "Backlog.md").write_text("All mine.\n")
    refresh_indexes(cfg, conn, NOW)
    assert _index(cfg).startswith("All mine.\n\n" + START)


def test_a_failed_write_is_a_warning_and_the_command_still_ends_well(tmp_path, monkeypatch, caplog):
    cfg = config(tmp_path)
    store(cfg).close()
    _hub(cfg, HIC, [_paper(1)])

    def full(path, text):
        raise OSError("disk full")
    monkeypatch.setattr(backlog_index, "write_atomic", full)
    with caplog.at_level(logging.WARNING):
        code, _ = _cli(cfg, monkeypatch, ["backlog", "notes"])
    assert code == 0 and any("Backlog.md was not updated (disk full)" in r.getMessage() for r in caplog.records)


# Each step that writes hub notes or reads their ticks leaves the index up to date.

@pytest.mark.parametrize("source, folder", [("backlog", "Backlog"), ("backfill", "Backfill")])
def test_the_notes_command_refreshes_its_index(tmp_path, monkeypatch, source, folder):
    cfg = config(tmp_path)
    store(cfg).close()
    _hub(cfg, HIC, [_paper(1)], folder=folder)
    assert _cli(cfg, monkeypatch, [source, "notes"])[0] == 0 and "1 unticked paper" in _index(cfg, folder)


def test_writing_a_batchs_notes_refreshes_the_index(tmp_path):
    # Backlog and backfill triage end each batch with this call.
    cfg = config(tmp_path)
    conn = store(cfg)
    _hub(cfg, HIC, [_paper(1)])
    write_backlog_notes(cfg, conn, NOW)
    assert "1 unticked paper" in _index(cfg)


def test_add_ticked_refreshes_the_index_and_its_dry_run_does_not(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    conn.close()
    _hub(cfg, HIC, [_paper(cid, mark="[x] ", doi="10.9/p"), _paper(77)])
    deps = Deps(send=FakeZotero(), runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY)
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": [], "collections": []}')
    assert _main(cfg, monkeypatch, ["add-ticked", "-n"], deps)[0] == 0
    assert not (_root(cfg) / "Backlog.md").exists()
    assert _main(cfg, monkeypatch, ["add-ticked"], deps)[0] == 0
    assert "1 unticked paper and 0 ticked and waiting" in _index(cfg)


def test_the_discovery_runs_past_note_step_refreshes_the_index(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Saved", doi="10.9/p1")
    show(conn, cid, 3, "backlog", "10.9/p1", f"{cfg.discovery_dir}/Backlog/{HIC}.md")
    _hub(cfg, HIC, [_paper(cid), _paper(50)])
    sunday.before_feeds(cfg, conn, [item("Saved", doi="10.9/p1")], datetime.now(timezone.utc), io.StringIO())
    assert "1 unticked paper and" in _index(cfg)


# ---------- found in review ----------

@pytest.mark.parametrize("gone", [START, END])
def test_text_written_after_a_marker_was_taken_out_is_never_replaced(tmp_path, gone):
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _hub(cfg, HIC, [_paper(1), _paper(2), _paper(3)])
    refresh_indexes(cfg, conn, NOW)
    path = _root(cfg) / "Backlog.md"
    path.write_text("Above.\n" + path.read_text().replace(gone, "") + "\nMY OWN WORDS\n")
    for left in ("2 unticked papers", "1 unticked paper"):
        note.write_text(note.read_text().replace("- [ ] ", "- [x] ", 1))
        refresh_indexes(cfg, conn, NOW)
        text = path.read_text()
        assert "Above." in text and "MY OWN WORDS" in text and left in text
        assert text.count(START) == text.count(END) == 1


def test_a_broken_concept_index_costs_only_the_index(tmp_path, caplog):
    cfg = config(tmp_path)
    conn = store(cfg)
    _map(cfg)
    _hub(cfg, HIC, [_paper(1)])
    cfg.index_dir.mkdir(parents=True, exist_ok=True)
    (cfg.index_dir / "concepts.yaml").write_text("- canonical: [x")
    with caplog.at_level(logging.WARNING):
        refresh_indexes(cfg, conn, NOW)
    assert any("Backlog.md was not updated" in r.getMessage() for r in caplog.records)


def test_a_preprint_and_its_published_version_ticked_in_one_run_are_added_once(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = add(conn, "One and the same paper", doi="10.1101/pre", preprint=True)
    pub = add(conn, "One and the same paper", doi="10.9/pub")
    assert pre != pub
    first = _hub(cfg, HIC, [_paper(pre, mark="[x] ", doi="10.1101/pre")])
    second = _hub(cfg, HIC, [_paper(pub, mark="[x] ", doi="10.9/pub")], folder="Backfill")
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert (len(result.added), result.already) == (1, 1)
    assert [t for t, _ in zot.created].count("items") == 1
    assert "added to Zotero" in first.read_text() and "already in Zotero" in second.read_text()


def test_add_ticked_counts_a_paper_saved_with_the_connector_as_in_the_library(tmp_path, monkeypatch):
    from zotwise.discovery.adds.run import ticks_step
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Saved by hand", doi="10.9/p1")
    conn.close()
    _hub(cfg, HIC, [_paper(cid)])
    ticks_step(cfg, [item("Saved by hand", doi="10.9/p1")], io.StringIO(),
               Deps(send=FakeZotero(), runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY))
    assert "0 unticked papers" in _index(cfg) and "1 hub note has nothing left." in _index(cfg)


def test_a_doi_with_brackets_is_still_told_when_its_tag_is_gone():
    doi = "10.1016/S0021-9673(01)00577-4"
    line = f"- **A** [doi.org/{doi}](https://doi.org/{doi})"
    assert add_boxes("## 2026\n" + line, {doi.lower()}).left == 1


def test_the_dry_run_counts_such_a_pair_once_too(tmp_path):
    from zotwise.discovery.adds import add_ticked
    cfg = config(tmp_path)
    conn = store(cfg)
    dois = ("10.1101/pre", "10.9/pub")
    _hub(cfg, HIC, [_paper(add(conn, "One and the same paper", doi=d), mark="[x] ", doi=d) for d in dois])
    got = add_ticked(cfg, conn, [], [], lambda: None, FakeCrossref(), TODAY, dry_run=True)
    assert (got.waiting, got.already) == (1, 1)
