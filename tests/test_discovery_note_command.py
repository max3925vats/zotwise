"""`discovery note`: the weekly note written from the verdicts already in the store, on a store under tmp_path.
No network, no model."""

import io
import json
from datetime import date

from zotwise.discovery import command
from zotwise.discovery.store import store_path
from zotwise.lock import DISCOVERY, locks

from sunday_fakes import VERSION, add, config, show, store

COUNTS = {"window": ["2026-11-08", "2026-11-22"], "scored": 40, "total": {"above_bar": 12},
          "feeds": {"journal": {"items": 30}}}


def _setup(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    conn = store(cfg)
    conn.execute("INSERT INTO runs (run_id, kind, start, \"end\", outcome, counts) VALUES (?,?,?,?,?,?)",
                 ("discovery-20261122T060000Z", "run", "2026-11-22T06:00:00+00:00", "2026-11-22T06:10:00+00:00",
                  "ok", json.dumps(COUNTS)))
    conn.commit()
    return cfg, conn


def _note(argv, out=None):
    return command.discovery_main(["note", *argv], out or io.StringIO())


def _folder(cfg):
    return cfg.vault_root / cfg.discovery_dir


def _today():
    return date.today().isoformat()


def test_writes_a_note_of_the_read_papers_not_yet_listed(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    fresh = add(conn, "Fresh read paper", doi="10.9/fresh")
    old = add(conn, "Listed before", doi="10.9/old")
    show(conn, old, 7, note_file="Literature/Discovery/2026-11-15 Discovery.md")
    add(conn, "Not for us", doi="10.9/not", verdict="not")
    out = io.StringIO()
    assert _note([], out) == 0
    path = _folder(cfg) / f"{_today()} Discovery.md"
    text = path.read_text()
    assert f"<!-- cand_id: {fresh} -->" in text and "Listed before" not in text and "Not for us" not in text.split(
        "## Highest-scored")[0]
    assert text.startswith("---\ntype: discovery\n") and "## Read" in text
    # Written by hand, the footer describes the papers it lists, not a run.
    assert "## These papers" in text and "## This run" not in text
    row = conn.execute("SELECT note_file FROM shown WHERE cand_id = ?", (fresh,)).fetchone()
    assert row[0] == f"Literature/Discovery/{_today()} Discovery.md"
    assert "read 1" in out.getvalue()


def test_the_footer_describes_the_papers_listed_not_the_newest_run(tmp_path, monkeypatch):
    # The papers were collected after the newest run, so its window, feeds and counts say nothing about them.
    cfg, conn = _setup(tmp_path, monkeypatch)
    conn.execute("INSERT INTO bars (model_version, kind, computed_at, bar_title_abstract, bar_title_only, "
                 "n_title_abstract, n_title_only) VALUES (?, 'cold', ?, 0.5, 0.5, 10, 10)",
                 (VERSION, "2026-12-01T00:00:00+00:00"))
    first = add(conn, "First new paper", doi="10.9/a", feeds=("topic",), run_id="collect-1")
    second = add(conn, "Second new paper", doi="10.9/b", feeds=("journal", "topic"), run_id="collect-2")
    for cid, seen in ((first, "2026-12-02T02:30:00+00:00"), (second, "2026-12-09T02:30:00+00:00")):
        conn.execute("UPDATE candidates SET first_seen = ? WHERE cand_id = ?", (seen, cid))
    conn.commit()
    assert _note([]) == 0
    text = (_folder(cfg) / f"{_today()} Discovery.md").read_text()
    footer = text.split("## These papers", 1)[1]
    assert "2026-11-08" not in text and "journal 30" not in footer and "Scored 40" not in footer
    assert "from: 2026-12-02\nto: 2026-12-09\n" in text
    assert "Dates covered: 2026-12-02 to 2026-12-09 (when these papers were first found)." in footer
    assert "journal 1, topic 2." in footer
    assert "Scored 2, above the bar 2, triaged 2, shown 2." in footer
    assert f"Score version: {VERSION}." in footer


def test_a_hand_note_is_recorded_as_the_newest_runs_note(tmp_path, monkeypatch):
    from zotwise.discovery.status import last_run_line
    cfg, conn = _setup(tmp_path, monkeypatch)
    add(conn, "Fresh read paper", doi="10.9/fresh")
    assert _note([]) == 0
    rel = f"Literature/Discovery/{_today()} Discovery.md"
    counts = json.loads(conn.execute("SELECT counts FROM runs WHERE run_id = 'discovery-20261122T060000Z'")
                        .fetchone()[0])
    assert counts["note"]["file"] == rel and counts["note"]["read"] == 1
    assert counts["window"] == COUNTS["window"]          # the run's own record is otherwise kept
    assert f"note {_today()} Discovery" in last_run_line(conn)


def test_a_hand_note_replaces_the_note_the_newest_run_wrote(tmp_path, monkeypatch):
    from zotwise.discovery.status import last_run_line
    cfg, conn = _setup(tmp_path, monkeypatch)
    own = {"file": "Literature/Discovery/2026-11-22 Discovery.md", "name": "2026-11-22 Discovery", "read": 4}
    conn.execute("UPDATE runs SET counts = ? WHERE run_id = 'discovery-20261122T060000Z'",
                 (json.dumps({**COUNTS, "note": own}),))
    conn.commit()
    add(conn, "Fresh read paper", doi="10.9/fresh")
    assert _note([]) == 0
    counts = json.loads(conn.execute("SELECT counts FROM runs WHERE run_id = 'discovery-20261122T060000Z'")
                        .fetchone()[0])
    assert counts["note"]["file"] == f"Literature/Discovery/{_today()} Discovery.md"
    assert counts["note"]["read"] == 1 and counts["note"]["by_hand"]
    line = last_run_line(conn)
    assert f"note {_today()} Discovery" in line and "2026-11-22 Discovery" not in line, line


def test_a_refresh_rewrites_the_same_file_and_keeps_ticks_and_marks(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    first = add(conn, "First paper", doi="10.9/a", score=0.9)
    second = add(conn, "Second paper", doi="10.9/b", score=0.8)
    assert _note([]) == 0
    path = _folder(cfg) / f"{_today()} Discovery.md"
    text = path.read_text()
    lines = text.split("\n")
    for i, line in enumerate(lines):
        if f"cand_id: {first} -->" in line:
            lines[i] = line.replace("- [ ] ", "- [x] ")
        if f"cand_id: {second} -->" in line:
            lines[i] = line.replace("- [ ] ", "- [x] ") + " added to Zotero, 2026-11-23"
    path.write_text("\n".join(lines))
    third = add(conn, "Third paper", doi="10.9/c", score=0.7)
    assert _note([]) == 0
    assert sorted(p.name for p in _folder(cfg).iterdir()) == [f"{_today()} Discovery.md"]
    text = path.read_text()
    assert "- [x] **First paper**" in text and "added to Zotero, 2026-11-23" in text
    assert f"<!-- cand_id: {third} -->" in text
    assert text.count(f"cand_id: {first} -->") == 1 and text.count(f"cand_id: {second} -->") == 1


def test_a_refresh_keeps_a_listed_paper_the_store_no_longer_lists(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    gone = add(conn, "Since added", doi="10.9/g")
    assert _note([]) == 0
    path = _folder(cfg) / f"{_today()} Discovery.md"
    path.write_text(path.read_text().replace("- [ ] **Since added**", "- [x] **Since added**"))
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (gone,))
    conn.commit()
    assert _note([]) == 0
    text = path.read_text()
    assert "- [x] **Since added**" in text and text.count(f"cand_id: {gone} -->") == 1
    assert text.index("## Read") < text.index("**Since added**") < text.index("## Preprints")


def test_nothing_new_writes_nothing(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    old = add(conn, "Listed before", doi="10.9/old")
    show(conn, old, 7, note_file="Literature/Discovery/2026-11-15 Discovery.md")
    out = io.StringIO()
    assert _note([], out) == 0
    assert not _folder(cfg).exists() or not list(_folder(cfg).iterdir())
    assert "no read papers to list" in out.getvalue()


def test_dry_run_writes_nothing_and_says_what_it_would_write(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    add(conn, "Fresh read paper", doi="10.9/fresh")
    conn.close()
    db = store_path(cfg.data_dir)
    before = db.read_bytes()
    out = io.StringIO()
    assert _note(["-n"], out) == 0
    assert db.read_bytes() == before
    assert not _folder(cfg).exists() or not list(_folder(cfg).iterdir())
    assert "would write" in out.getvalue() and "Fresh read paper" in out.getvalue()


def test_waits_for_no_one_when_the_discovery_lock_is_held(tmp_path, monkeypatch):
    cfg, conn = _setup(tmp_path, monkeypatch)
    add(conn, "Fresh read paper", doi="10.9/fresh")
    with locks(cfg.data_dir, (DISCOVERY,), "someone else", lambda m: None):
        assert _note([]) == 5
    assert not _folder(cfg).exists() or not list(_folder(cfg).iterdir())


def test_write_note_is_an_app_action_with_a_dry_twin_a_chat_may_run():
    from zotwise.control.actions import find
    write, dry = find("discovery.note"), find("discovery.note.dry_run")
    assert write.kind == "write" and write.locks == "discovery" and not write.chat and not write.network
    assert dry.chat and dry.fixed == ("--dry-run",)
    assert write.line.startswith("Write note")


def test_a_run_that_skipped_triage_on_a_store_without_triage_tables_still_writes_its_note(tmp_path):
    # A first scheduled run at the weekly cap never creates the triage tables; its note must still be written.
    from datetime import datetime, timezone

    from zotwise.discovery import sunday
    from zotwise.discovery.labels import LabelStats
    from zotwise.discovery.pastnotes import MoveStats
    from zotwise.discovery.store import open_store
    cfg = config(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT INTO runs (run_id, kind, start, outcome, counts) VALUES (?,?,?,?,?)",
                 ("r1", "run", "2026-11-22T06:00:00+00:00", "ok", json.dumps(COUNTS)))
    conn.commit()
    out = io.StringIO()
    code = sunday.after_triage(cfg, conn, "r1", datetime.now(timezone.utc), sunday.Before(LabelStats(), MoveStats()),
                               0, 0, "", out, skipped="Triage skipped: weekly usage 95% (cap 60%)")
    assert code == 0 and list(_folder(cfg).iterdir())
    # The run records how many it triaged and how many stay due, and its last line gives the outcome in parts.
    tri = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["triage"]
    assert tri["triaged"] == 0 and "due_after" in tri
    last = out.getvalue().splitlines()[-1]
    assert last.startswith("Outcome: feeds ok · triage skipped (weekly usage 95% (cap 60%)) · note "), last


def test_a_refresh_recreates_a_missing_section_before_a_hand_notes_footer():
    from zotwise.discovery.note_refresh import merged
    old = "## Read\n\n- [x] **Gone** <!-- cand_id: 9 -->\n\n## These papers\n\nold footer\n"
    new = "## Preprints (not peer reviewed)\n\nNone this week\n\n## These papers\n\nnew footer\n"
    text = merged(old, new)
    assert text.index("## Read") < text.index("**Gone**") < text.index("## These papers")


def test_no_store_yet_writes_nothing_and_creates_no_store(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert _note([], out) == 0
    assert "no discovery store yet" in out.getvalue()
    assert not store_path(cfg.data_dir).exists()
