"""Which stored paper a note line means (its tag checked against its DOI link), what counts as zotwise's mark on a
line, and the ticked lines a run names as left."""

import io

import pytest

from alert_fakes import FakeJson
from sunday_fakes import NOW, add, config, item, show, store
from test_discovery_adds import TODAY, FakeCrossref, FakeZotero, _keychain, _line, _main, _note, _run
from test_discovery_preprints import PUBLISHED, _finder, _published_oa
from zotwise.discovery import preprints
from zotwise.discovery.adds import add_ticked
from zotwise.discovery.adds.papers import Papers
from zotwise.discovery.adds.run import Deps, ticks_step
from zotwise.discovery.adds.ticks import is_marked, mark_lines, read_ticks
from zotwise.discovery.backlog_index import refresh_indexes
from zotwise.discovery.note_refresh import merged
from zotwise.discovery.store import Candidate, upsert

PRE = "10.1101/2021.07.13.452154"
WEEK = "2026-11-22 Discovery.md"
REL = f"Literature/Discovery/{WEEK}"


def _hub(cfg, lines, name="HIC"):
    folder = cfg.vault_root / cfg.discovery_dir / "Backlog"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{name}.md").write_text("## 2026\n\n" + "\n".join(lines) + "\n", encoding="utf-8")
    return folder / f"{name}.md"


def _by_store(conn, pre_id):
    """A sighting of the published version, naming its preprint, takes the preprint in."""
    return upsert(conn, Candidate(title="Paper, in its final form", doi=PUBLISHED, preprint_doi=PRE,
                                  authors=({"family": "Lee"},)), "journal", "d", "run2", NOW)


def _by_lookup(conn, pre_id):
    """The published-version lookup finds it."""
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{PRE}": {"collection": [
        {"version": "1", "published": PUBLISHED}]}})
    rows = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (pre_id,)).fetchall()
    preprints.look_up(conn, _finder(_published_oa(), biorxiv=biorxiv), rows, [], lambda: NOW)
    conn.commit()
    return int(conn.execute("SELECT cand_id FROM candidates WHERE doi = ?", (PUBLISHED,)).fetchone()[0])


def _preprint(conn):
    """A preprint with a later candidate above it, so its number is not given out again."""
    pre = add(conn, "Paper", doi=PRE, preprint=True)
    add(conn, "Later", doi="10.9/later")
    return pre


def _gone(conn, cid):
    return conn.execute("SELECT 1 FROM candidates WHERE cand_id = ?", (cid,)).fetchone() is None


def _items(zot):
    return [r for t, r in zot.created if t == "items"]


# ---------- which paper a line means ----------

@pytest.mark.parametrize("merge", [_by_store, _by_lookup])
def test_a_tick_on_a_preprint_adds_the_published_version_it_was_merged_into(tmp_path, merge):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    note = _note(cfg, WEEK, [_line(pre, doi=PRE)])
    pub = merge(conn, pre)
    assert _gone(conn, pre) and pub != pre
    zot = FakeZotero()
    result = _run(cfg, conn, zot)
    assert len(result.added) == 1 and not result.left and [r["DOI"] for r in _items(zot)] == [PUBLISHED]
    assert f"<!-- cand_id: {pre} --> added to Zotero, 2026-12-13" in note.read_text()
    assert [tuple(r) for r in conn.execute("SELECT cand_id, outcome FROM zotero_adds")] == [(pub, "added")]
    assert _run(cfg, conn, zot).added == [] and len(_items(zot)) == 1


def test_a_preprint_and_the_version_that_took_it_in_ticked_in_two_notes_are_one_add(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    pub = _by_store(conn, pre)
    first, second = _note(cfg, WEEK, [_line(pre, doi=PRE)]), _hub(cfg, [_line(pub, doi=PUBLISHED)])
    zot = FakeZotero()
    dry = add_ticked(cfg, conn, [], [], lambda: None, FakeCrossref(), TODAY, dry_run=True)
    assert (dry.waiting, dry.already) == (1, 1)
    result = _run(cfg, conn, zot)
    assert (len(result.added), result.already, len(_items(zot))) == (1, 1, 1)
    assert "added to Zotero, 2026-12-13" in first.read_text() and "already in Zotero" in second.read_text()


@pytest.mark.parametrize("held", [PUBLISHED, PRE])
def test_a_merged_preprint_whose_paper_is_in_the_library_is_already_there(tmp_path, held):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    note = _note(cfg, WEEK, [_line(pre, doi=PRE)])
    _by_store(conn, pre)
    zot = FakeZotero()
    result = _run(cfg, conn, zot, items=[item("Under some other title", doi=held)])
    assert result.already == 1 and zot.created == [] and "--> already in Zotero" in note.read_text()


def test_a_tag_whose_number_went_to_another_paper_never_adds_that_paper(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pub = add(conn, "Paper", doi=PUBLISHED)
    pre = add(conn, "Paper", doi=PRE, preprint=True)
    note = _note(cfg, WEEK, [_line(pre, doi=PRE)])
    assert _by_store(conn, pre) == pub and _gone(conn, pre)
    other = add(conn, "Another paper", doi="10.9/another")
    assert other == pre                                     # the store gave the number out again
    zot = FakeZotero()
    assert _run(cfg, conn, zot).added == ["Paper"]
    assert [r["DOI"] for r in _items(zot)] == [PUBLISHED] and "added to Zotero" in note.read_text()
    # With nothing to tell the line's own paper by, it waits; the other paper is still not taken.
    _note(cfg, WEEK, [_line(other, doi="10.9/not-stored")])
    result = _run(cfg, conn, zot)
    assert result.added == [] and [x.title for x in result.left] == ["Paper"] and len(_items(zot)) == 1


def test_with_no_doi_link_the_tag_alone_decides(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    _note(cfg, WEEK, [f"- [x] **Paper** (J, 2026). No DOI. <!-- cand_id: {cid} --> compare "
                      "[doi.org/10.9/zz](https://doi.org/10.9/zz)"])        # a link of his own, after the tag
    assert _run(cfg, conn, FakeZotero()).added == ["Paper"]


def test_a_doi_with_brackets_is_read_whole(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    doi = "10.1016/s0021-9673(01)00577-4"
    cid = add(conn, "Paper", doi=doi)
    papers = Papers(conn)
    assert papers.find(cid, _line(cid, doi=doi), REL) == cid
    assert papers.find(9999, _line(9999, doi=doi.upper()), REL) == cid
    # The visible text edited by hand: the link itself still tells the paper.
    assert papers.find(9999, f"- [x] **P** [here](https://doi.org/{doi}) (mine) <!-- cand_id: 9999 -->", REL) == cid


@pytest.mark.parametrize("matches", [0, 2])
def test_two_papers_or_none_for_the_link_leave_the_tick_waiting_and_named(tmp_path, matches):
    cfg = config(tmp_path)
    conn = store(cfg)
    for i in range(matches):
        cid = add(conn, f"Version {i}", doi=f"10.9/v{i}")
        conn.execute("UPDATE candidates SET preprint_doi = ? WHERE cand_id = ?", (PRE, cid))
    note = _note(cfg, WEEK, [_line(9999, "Lost paper", doi=PRE)])
    before, zot = note.read_text(), FakeZotero()
    result = _run(cfg, conn, zot)
    assert zot.created == [] and note.read_text() == before
    assert [(x.note, x.title) for x in result.left] == [(WEEK[:-3], "Lost paper")]


def test_a_published_paper_naming_another_preprint_is_found_through_the_notes_record(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    show(conn, pre, 3, "preprint", PRE, REL)
    pub = add(conn, "Final", doi=PUBLISHED)
    conn.execute("UPDATE candidates SET preprint_doi = '10.1101/first' WHERE cand_id = ?", (pub,))
    assert _by_store(conn, pre) == pub and _gone(conn, pre)
    assert conn.execute("SELECT preprint_doi FROM candidates WHERE cand_id = ?", (pub,)).fetchone()[0] == "10.1101/first"
    papers = Papers(conn)
    assert papers.find(pre, _line(pre, doi=PRE), REL) == pub
    assert papers.find(pre, _line(pre, doi=PRE), "Literature/Discovery/another note.md") is None
    # The library holds the preprint itself: its DOI is known only from the line.
    _note(cfg, WEEK, [_line(pre, doi=PRE)])
    assert _run(cfg, conn, FakeZotero(), items=[item("Some title", doi=PRE)]).already == 1


def test_the_lookup_reads_the_store_once_however_many_lines(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    ids = [add(conn, f"P{i}", doi=f"10.9/p{i}") for i in range(30)]
    asked = []
    conn.set_trace_callback(asked.append)
    papers = Papers(conn)
    assert [papers.find(9000 + c, _line(9000 + c, doi=f"10.9/p{i}"), REL) for i, c in enumerate(ids)] == ids
    assert len(asked) <= 2


def test_the_index_counts_a_merged_preprint_as_its_published_version(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    pub = _by_store(conn, pre)
    _hub(cfg, [_line(pre, doi=PRE, box=" "), _line(pub, doi=PUBLISHED, box=" "), _line(777, doi="10.9/gone", box=" ")])
    refresh_indexes(cfg, conn, NOW)
    index = cfg.vault_root / cfg.discovery_dir / "Backlog.md"
    assert "2 unticked papers and" in index.read_text()              # the two versions are one paper
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (pub,))
    refresh_indexes(cfg, conn, NOW)
    assert "1 unticked paper and" in index.read_text()


def test_a_reading_list_tick_goes_by_its_number(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Paper", doi="10.9/p")
    assert Papers(conn).find(cid, "", "list close") == cid and Papers(conn).find(4040, "", "list close") is None


# ---------- what counts as a mark ----------

TAG = "<!-- cand_id: 7 -->"
HEAD = "- [x] **Paper** (J, 2026)."


@pytest.mark.parametrize("line", [
    f"- [x] **Why it is already in Zotero** (J, 2026). {TAG}",
    f"- [x] **How papers are added to Zotero, 2026-12-13** {TAG}",
    f"- [x] **P** already in Zotero {TAG}",
    f"{HEAD} {TAG} already in Zotero, I think",
    f"{HEAD} {TAG} is this already in Zotero?",
    f"{HEAD} {TAG} added to Zotero",
    f"{HEAD} {TAG} added to Zotero, soon",
    f"{HEAD} {TAG} was it added to Zotero, 2026-12-13 or later",
    f"{HEAD} {TAG} no identifier",
    f"{HEAD} {TAG} (added 2026-12-14)",
])
def test_the_words_alone_are_not_a_mark(line):
    assert not is_marked(line)


@pytest.mark.parametrize("mark", ["added to Zotero, 2026-12-13", "already in Zotero", "no identifier, not added"])
@pytest.mark.parametrize("line", ["{h} {t} {m}", "{h} {t} ask Lee about it {m}", "{h} {t} {m} good methods section",
                                  "{h} {t} {m} (added 2026-12-14)", "{h} {t} ask Lee {m} (added 2026-12-14)",
                                  "> {h} {t} {m}", "{h} `#c7` {m}", "{h} {t} {m}  "])
def test_each_exact_mark_after_the_tag_or_at_the_end_counts(line, mark):
    assert is_marked(line.format(h=HEAD, t=TAG, m=mark))


def test_a_tick_beside_your_own_words_is_read_and_added(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    cid = add(conn, "Why it is already in Zotero", doi="10.9/p")
    line = _line(cid, "Why it is already in Zotero").replace("-->", "--> already in Zotero, I think")
    note = _note(cfg, WEEK, [line])
    assert len(read_ticks(note.parent)) == 1
    _run(cfg, conn, FakeZotero())
    assert "--> already in Zotero, I think added to Zotero, 2026-12-13\n" in note.read_text()
    assert read_ticks(note.parent) == []


def test_rewriting_a_weekly_note_uses_the_same_rule():
    new = f"## Read\n\n- [ ] **New text** {TAG}\n"
    kept = merged(f"## Read\n\n- [ ] **Old** {TAG} already in Zotero\n", new)
    replaced = merged(f"## Read\n\n- [ ] **Already in Zotero: already in Zotero** {TAG}\n", new)
    assert "**Old**" in kept and "**New text**" in replaced


# ---------- the ticked lines left ----------

def test_the_lines_left_are_named_by_note_and_title_in_the_run_and_the_dry_run(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    ids = {n: add(conn, n, doi=f"10.9/{n}") for n in ("typed", "recorded", "held", "bare", "open", "good")}
    conn.execute("INSERT INTO zotero_adds VALUES (?, 'K', 'added', 't', 'n')", (ids["recorded"],))
    conn.commit()
    lines = [_line(ids[n], n, doi=f"10.9/{n}").replace("-->", "--> already in Zotero")
             for n in ("typed", "recorded", "held")]
    lines += [_line(ids["bare"], "bare", doi="10.9/bare").replace("-->", "--> no identifier, not added"),
              _line(ids["open"], "open", " ", "10.9/open").replace("-->", "--> already in Zotero"),
              "- [x] **no tag** (J, 2026). [doi.org/10.9/x](https://doi.org/10.9/x)",
              "- [x] **no tag, marked** (J, 2026). added to Zotero, 2026-12-01",
              "- [x] my own task", "- [x] read the **bold** one",
              _line(9999, "lost", doi="10.9/lost"), _line(ids["good"], "good", doi="10.9/good")]
    note = _note(cfg, WEEK, lines)
    before = note.read_text()
    items = [item("held, under another title", doi="10.9/held")]
    out = io.StringIO()
    dry = add_ticked(cfg, conn, items, [], lambda: None, FakeCrossref(), TODAY, out, dry_run=True)
    want = {(WEEK[:-3], t) for t in ("typed", "no tag", "lost")}
    assert {(x.note, x.title) for x in dry.left} == want and len(dry.left) == 3
    assert note.read_text() == before and dry.line().endswith(", 3 ticked lines left")
    for title in ("typed", "no tag", "lost"):
        assert any(f"{WEEK[:-3]}: {title} (" in x for x in out.getvalue().splitlines())
    real = _run(cfg, conn, FakeZotero(), items=items)
    assert real.left == dry.left and real.added == ["good"]
    assert "**typed**" in note.read_text() and note.read_text().count("added to Zotero, 2026-12-13") == 1


def test_a_long_list_is_cut_on_the_terminal_and_whole_in_the_run_log(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    store(cfg).close()
    _note(cfg, WEEK, [_line(9000 + i, f"lost {i:02d}", doi=f"10.9/lost{i}") for i in range(12)])
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": [], "collections": []}')
    deps = Deps(send=FakeZotero(), runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY)
    logged = []
    monkeypatch.setattr("zotwise.discovery.adds.command.detail", lambda text, out=None: logged.append(text))
    code, text = _main(cfg, monkeypatch, ["add-ticked", "-n"], deps)
    assert code == 0 and "12 ticked lines left" in text and "+7 more" in text and "lost 11" not in text
    assert any("lost 11" in x for x in logged)


def test_the_count_of_lines_left_is_kept_for_the_app(tmp_path):
    from zotwise.control.status import snapshot
    cfg = config(tmp_path)
    conn = store(cfg)
    note = _note(cfg, WEEK, [_line(9999, doi="10.9/lost")])
    deps = Deps(send=FakeZotero(), runner=_keychain, crossref=FakeCrossref(), today=lambda: TODAY)

    def shown():
        return snapshot(cfg, ["discovery"])["discovery"]["value"]["ticked_left"]
    assert shown() is None                                             # no run has counted yet
    ticks_step(cfg, [], io.StringIO(), deps, dry_run=True)
    assert shown() is None
    ticks_step(cfg, [], io.StringIO(), deps)
    assert shown() == 1
    note.write_text("## Read\n")
    ticks_step(cfg, [], io.StringIO(), deps)
    assert shown() == 0
    conn.close()


# ---------- a line with more than one link, two ticks of one paper, a note edited meanwhile ----------

OWN, MINE = "[doi.org/{0}](https://doi.org/{0})", " cf [B](https://doi.org/{0})"


@pytest.mark.parametrize("before", [False, True])
def test_a_link_of_your_own_beside_zotwises_never_stands_for_the_paper(tmp_path, before):
    cfg = config(tmp_path)
    conn = store(cfg)
    a, b = add(conn, "Paper", doi="10.9/a"), add(conn, "Compared", doi="10.9/b")
    mine, own = MINE.format("10.9/b"), OWN.format("10.9/a")
    line = f"- [x] **Paper** (J, 2026).{mine if before else ''} {own}{'' if before else mine} <!-- cand_id: {a} -->"
    note = _note(cfg, WEEK, [line])
    papers = Papers(conn)
    assert papers.find(a, line, REL) == a and papers.find(9999, line, REL) == a and b != a
    assert _run(cfg, conn, FakeZotero(), items=[item("Some other title", doi="10.9/b")]).added == ["Paper"]
    assert "added to Zotero, 2026-12-13" in note.read_text()


def test_a_merged_preprint_beside_a_link_of_your_own_still_adds_its_published_version(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    add(conn, "Compared", doi="10.9/b")
    _note(cfg, WEEK, [_line(pre, doi=PRE).replace(" <!--", MINE.format("10.9/b") + " <!--")])
    _by_store(conn, pre)
    zot = FakeZotero()
    _run(cfg, conn, zot)
    assert [r["DOI"] for r in _items(zot)] == [PUBLISHED]


@pytest.mark.parametrize("order", [("pre", "pub"), ("pub", "pre")])
def test_two_ticks_of_a_paper_agree_on_the_library_in_either_order_and_in_the_dry_run(tmp_path, order):
    cfg = config(tmp_path)
    conn = store(cfg)
    pre = _preprint(conn)
    show(conn, pre, 3, "preprint", PRE, REL)
    pub = add(conn, "Final", doi=PUBLISHED)
    conn.execute("UPDATE candidates SET preprint_doi = '10.1101/first' WHERE cand_id = ?", (pub,))
    _by_store(conn, pre)
    lines = {"pre": _line(pre, doi=PRE), "pub": _line(pub, "Final", doi=PUBLISHED)}
    _note(cfg, WEEK, [lines[x] for x in order])
    held, zot = [item("Some title", doi=PRE)], FakeZotero()
    dry = add_ticked(cfg, conn, held, [], lambda: None, FakeCrossref(), TODAY, dry_run=True)
    real = _run(cfg, conn, zot, items=held)
    assert (dry.waiting, dry.already) == (0, 2) and (real.added, real.already) == ([], 2) and zot.created == []


def test_a_mark_never_lands_on_another_paper_with_the_same_number(tmp_path):
    cfg = config(tmp_path)
    new, old = _line(5, "New", doi="10.9/new"), _line(5, "Old", doi="10.9/old")
    note = _note(cfg, WEEK, ["filler", "filler", new, old])
    tick = next(t for t in read_ticks(note.parent) if "Old" in t.text)

    def after(*lines):
        _note(cfg, WEEK, list(lines))
        mark_lines([(tick, "already in Zotero")])
        return [x for x in note.read_text().split("\n") if x.endswith("already in Zotero")]
    assert [x[:13] for x in after(new, old)] == ["- [x] **Old**"]                    # moved up
    typed = old.replace("-->", "--> ask Lee")
    assert [x[:13] for x in after(new, typed)] == ["- [x] **Old**"]                  # and words typed on it
    assert after(new) == []                                                          # and gone
