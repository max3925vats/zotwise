"""Backlog notes by hub."""

from datetime import date, datetime, timezone

from zotwise.discovery.backlog.notes import insert_items, note_header, note_name, write_backlog_notes
from zotwise.discovery.pastnotes import update_past_notes
from zotwise.discovery.store import open_store, store_path

from test_discovery_backlog_triage import _run, _seed, env  # noqa: F401  (the fixture)
from triage_fakes import HUBS, FakeTriage, verdict_line

NOW = datetime(2026, 11, 25, 12, tzinfo=timezone.utc)


def _writer(calls):
    """calls: cand_id -> (verdict, hubs)."""
    def write(records):
        return "".join(verdict_line(r, *calls.get(r["cand_id"], ("not", ())), reason="fits the hub") + "\n"
                       for r in records)
    return write


def test_note_names():
    assert note_name("Ion exchange") == "Ion exchange.md" and note_name(None) == "Other.md"
    assert note_name("A/B: tests?") == "a-b-tests.md"
    assert note_name("Calibration 2026-01-01") == "Hub Calibration 2026-01-01.md"


def test_notes_group_by_first_hub_newest_year_first_and_never_twice(env):  # noqa: F811
    ids = _seed(env, 6, months=("2024-05-01", "2026-03-10", "2025-07-07"))
    hic, ads = HUBS[0][0], HUBS[1][0]
    calls = {ids[0]: ("read", (hic,)), ids[1]: ("read", (hic, ads)), ids[2]: ("read", (ads,)),
             ids[4]: ("read", ())}
    code, text, res = _run(["--route", "subscription"], FakeTriage(write=_writer(calls)))
    assert code == 0, text
    assert "Backlog notes: 4 new items in 3 notes" in text
    folder = env.vault_root / env.discovery_dir / "Backlog"
    hic_note = (folder / f"{hic}.md").read_text()
    assert hic_note.startswith("---\ntype: discovery-backlog\n")
    # ids[1] is from 2026, ids[0] from 2024: the 2026 heading comes first.
    assert hic_note.index("## 2026") < hic_note.index("## 2024")
    assert f"<!-- cand_id: {ids[1]} -->" in hic_note and f"<!-- cand_id: {ids[0]} -->" in hic_note
    assert "Found by: scholar_alert (backlog)." in hic_note
    assert hic_note.count("\n- [ ] **") == 2 and "\n- **" not in hic_note
    assert "Tick a paper's box to add it to Zotero" in hic_note and "saving from its DOI link" in hic_note
    assert f"<!-- cand_id: {ids[4]} -->" in (folder / "Other.md").read_text()
    assert f"<!-- cand_id: {ids[2]} -->" in (folder / f"{ads}.md").read_text()
    conn = open_store(store_path(env.data_dir))
    shown = {int(r[0]): (r[1], r[2]) for r in conn.execute("SELECT cand_id, section, note_file FROM shown")}
    assert set(shown) == {ids[0], ids[1], ids[2], ids[4]}
    assert shown[ids[0]] == ("backlog", f"{env.discovery_dir}/Backlog/{hic}.md")
    assert write_backlog_notes(env, conn, NOW) == ""       # nothing new: nothing written
    assert hic_note == (folder / f"{hic}.md").read_text()


def test_a_saved_paper_moves_and_the_move_survives_new_items(env):  # noqa: F811
    ids = _seed(env, 4, months=("2026-03-10",))
    hic = HUBS[0][0]
    _run(["--route", "subscription", "--to", "2026-03-10"], FakeTriage(write=_writer({ids[0]: ("read", (hic,))})))
    conn = open_store(store_path(env.data_dir))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'zotero_save', 't')",
                 (ids[0],))
    conn.commit()
    stats = update_past_notes(conn, env.vault_root, {"10.9/b0": date(2026, 11, 30)}, date(2026, 12, 1))
    assert stats.moved == 1
    path = env.vault_root / env.discovery_dir / "Backlog" / f"{hic}.md"
    assert "## Added to library" in path.read_text() and "(added 2026-11-30)" in path.read_text()
    # A new item for the same hub is inserted; the moved one stays under Added to library.
    conn.execute("UPDATE triage SET verdict = 'close', hubs = ? WHERE cand_id = ?", (f'["{hic}"]', ids[2]))
    conn.commit()
    assert write_backlog_notes(env, conn, NOW).startswith("Backlog notes: 1 new items in 1 notes")
    text = path.read_text()
    assert text.index(f"cand_id: {ids[2]} ") < text.index("## Added to library") < text.index(f"cand_id: {ids[0]} ")
    assert "(added 2026-11-30)" in text


def test_a_hand_written_line_survives_a_later_run_that_adds_items(env):  # noqa: F811
    ids = _seed(env, 4, months=("2026-03-10",))
    hic = HUBS[0][0]
    _run(["--route", "subscription", "--to", "2026-03-10"], FakeTriage(write=_writer({ids[0]: ("read", (hic,))})))
    path = env.vault_root / env.discovery_dir / "Backlog" / f"{hic}.md"
    before = path.read_text()
    mine = ["My note: read the methods first.", "- [x] asked a colleague about this one"]
    path.write_text(before.replace("## 2026\n", "## 2026\n" + mine[0] + "\n") + mine[1] + "\n")
    edited = path.read_text()
    conn = open_store(store_path(env.data_dir))
    conn.execute("UPDATE triage SET verdict = 'close', hubs = ? WHERE cand_id = ?", (f'["{hic}"]', ids[2]))
    conn.commit()
    assert write_backlog_notes(env, conn, NOW).startswith("Backlog notes: 1 new items in 1 notes")
    after = path.read_text()
    assert f"cand_id: {ids[2]} " in after
    # Every line written before (hand edits included) is still there, in the same order.
    old, new = edited.rstrip("\n").split("\n"), after.rstrip("\n").split("\n")
    it = iter(new)
    assert all(line in it for line in old)
    assert after.index(mine[0]) < after.index(f"cand_id: {ids[0]} ") < after.index(f"cand_id: {ids[2]} ")


def test_insert_items_adds_missing_year_headings_in_order_and_keeps_other_lines():
    text = note_header("H", "2026-11-25") + "\n## 2025\n\n- a\n  why a\nhand line\n\n## Added to library\n\n- z\n"
    out = insert_items(text, {"2026": ["- n26"], "2024": ["- n24"], "2025": ["- n25"], "Unknown year": ["- nu"]})
    for line in text.rstrip("\n").split("\n"):
        assert line in out.split("\n")
    order = ["## 2026", "- n26", "## 2025", "- a", "hand line", "- n25", "## 2024", "- n24", "## Unknown year",
             "- nu", "## Added to library", "- z"]
    pos = [out.split("\n").index(x) for x in order]
    assert pos == sorted(pos)


def test_a_stop_between_two_notes_lists_no_item_twice(env, monkeypatch):  # noqa: F811
    # The notes are written one at a time. A stop after the first is written (a crash, a full disk on the second)
    # must not leave its items without their `shown` rows, or the next notes run lists them in it again.
    from zotwise.discovery.backlog import notes as backlog_notes
    ids = _seed(env, 4, months=("2026-03-10",))
    hic, ads = HUBS[0][0], HUBS[1][0]
    calls = {ids[0]: ("read", (hic,)), ids[1]: ("read", (ads,))}
    _run(["--route", "subscription"], FakeTriage(write=_writer(calls)))
    folder = env.vault_root / env.discovery_dir / "Backlog"
    conn = open_store(store_path(env.data_dir))
    conn.execute("DELETE FROM shown")              # as before any notes run
    conn.commit()
    for name in (f"{hic}.md", f"{ads}.md"):
        (folder / name).unlink()
    real = backlog_notes.write_atomic
    written = []

    def second_fails(path, text):
        if path.parent == folder and path.name in (f"{hic}.md", f"{ads}.md"):
            if written:
                raise OSError("disk full")
            written.append(path.name)
        return real(path, text)
    monkeypatch.setattr(backlog_notes, "write_atomic", second_fails)
    try:
        write_backlog_notes(env, conn, NOW)
    except OSError:
        pass
    conn.close()
    monkeypatch.setattr(backlog_notes, "write_atomic", real)
    conn = open_store(store_path(env.data_dir))
    write_backlog_notes(env, conn, NOW)
    conn.close()
    for name, cid in ((f"{hic}.md", ids[0]), (f"{ads}.md", ids[1])):
        text = (folder / name).read_text()
        assert text.count(f"<!-- cand_id: {cid} -->") == 1, text
