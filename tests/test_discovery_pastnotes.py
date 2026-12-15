"""Updating past notes: saved papers move to Added to library in every note that lists
them. Notes and store under tmp_path; no network."""

import os
from datetime import date

import pytest

from zotwise.discovery import pastnotes
from zotwise.discovery.labels import sync_labels
from zotwise.discovery.note import write_note
from zotwise.discovery.pastnotes import move_items, update_past_notes

from sunday_fakes import NOW, add, config, item, show, store

NOTE = """---
type: discovery
---
# Discovery 2026-11-15

## Close

- **A** (J, 2026). Lee et al. [doi.org/10.9/a](https://doi.org/10.9/a) <!-- cand_id: 1 -->
  Why: a. Found by: journal.
- **B** (J, 2026). Lee et al. [doi.org/10.9/b](https://doi.org/10.9/b) <!-- cand_id: 2 -->
  Why: b. Found by: journal.

## Adjacent

- **C** (J, 2026). Lee et al. [doi.org/10.9/c](https://doi.org/10.9/c) <!-- cand_id: 3 -->
  Why: c. Found by: topic.

## This run

Dates covered: 2026-11-01 to 2026-11-15.
"""


def test_move_items_moves_the_line_and_its_why_line_in_order_added():
    text, moved, missing = move_items(NOTE, [("10.9/c", date(2026, 11, 16)), ("10.9/a", date(2026, 11, 18))])
    assert moved == ["10.9/c", "10.9/a"] and missing == []
    assert text.endswith(
        "Dates covered: 2026-11-01 to 2026-11-15.\n\n## Added to library\n\n"
        "- **C** (J, 2026). Lee et al. [doi.org/10.9/c](https://doi.org/10.9/c) <!-- cand_id: 3 --> (added 2026-11-16)\n"
        "  Why: c. Found by: topic.\n"
        "- **A** (J, 2026). Lee et al. [doi.org/10.9/a](https://doi.org/10.9/a) <!-- cand_id: 1 --> (added 2026-11-18)\n"
        "  Why: a. Found by: journal.\n")
    # Every other line is as written, the now empty Adjacent heading included.
    rest = text.split("## Added to library")[0]
    assert "## Adjacent\n\n\n## This run" in rest and "- **B**" in rest and "**A**" not in rest
    # A later move appends to the section that is there.
    again, moved, _ = move_items(text, [("10.9/b", date(2026, 11, 20))])
    assert again.count("## Added to library") == 1 and again.endswith("(added 2026-11-20)\n  Why: b. Found by: journal.\n")


def test_matching_is_by_the_doi_link_not_the_title_and_a_missing_line_is_reported():
    edited = NOTE.replace("**A**", "**A, retitled by hand**").replace(
        "- **C** (J, 2026). Lee et al. [doi.org/10.9/c](https://doi.org/10.9/c) <!-- cand_id: 3 -->\n"
        "  Why: c. Found by: topic.\n", "")
    text, moved, missing = move_items(edited, [("10.9/A", date(2026, 11, 16)), ("10.9/c", date(2026, 11, 16))])
    assert moved == ["10.9/A"] and missing == ["10.9/c"]
    assert "**A, retitled by hand**" in text.split("## Added to library")[1]
    untouched, moved, missing = move_items(NOTE, [("10.9/zzz", date(2026, 11, 16))])
    assert untouched == NOTE and moved == []


def _note(cfg, name, text):
    folder = cfg.vault_root / cfg.discovery_dir
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)
    return f"{cfg.discovery_dir}/{name}"


def test_update_moves_saves_in_every_note_once_and_leaves_other_notes_alone(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    a = add(conn, "A", doi="10.9/a")
    b = add(conn, "B", doi="10.9/b")
    one = _note(cfg, "2026-11-15 Discovery.md", NOTE)
    other = _note(cfg, "2026-11-08 Discovery.md", NOTE.replace("10.9/a", "10.9/x"))
    show(conn, a, 7, doi="10.9/a", note_file=one)
    show(conn, b, 14, doi="10.9/b", note_file=other)
    stamp = os.stat(cfg.vault_root / other).st_mtime_ns
    sync_labels(conn, [item("A", doi="10.9/a", added_days_ago=2)], NOW)
    stats = update_past_notes(conn, cfg.vault_root, {"10.9/a": date(2026, 11, 20)}, NOW.date())
    assert stats.moved == 1 and stats.notes_changed == [one] and stats.missing == []
    assert "(added 2026-11-20)" in (cfg.vault_root / one).read_text()
    assert os.stat(cfg.vault_root / other).st_mtime_ns == stamp           # nothing to move: not rewritten
    assert list((cfg.vault_root / cfg.discovery_dir).glob(".*.tmp")) == []
    # The next run has nothing new to move.
    assert update_past_notes(conn, cfg.vault_root, {}, NOW.date()).moved == 0


def test_a_missing_line_is_logged_once_and_trial_notes_are_never_touched(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    a = add(conn, "A", doi="10.9/gone")
    t = add(conn, "T", doi="10.9/a")
    one = _note(cfg, "2026-11-15 Discovery.md", NOTE)
    trial = _note(cfg, "Triage trial 2026-11-22.md", NOTE)
    show(conn, a, 7, doi="10.9/gone", note_file=one)
    show(conn, t, 7, doi="10.9/a", note_file=trial)
    sync_labels(conn, [item("A", doi="10.9/gone"), item("T", doi="10.9/a")], NOW)
    stats = update_past_notes(conn, cfg.vault_root, {}, NOW.date())
    assert stats.missing == [(one, "10.9/gone")] and stats.moved == 0
    assert "line not found, left alone: 10.9/gone" in "\n".join(stats.lines())
    assert (cfg.vault_root / trial).read_text() == NOTE and (cfg.vault_root / one).read_text() == NOTE
    assert update_past_notes(conn, cfg.vault_root, {}, NOW.date()).missing == []     # logged once


def test_first_run_backfills_every_saved_paper_in_existing_notes(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    ids = [add(conn, t, doi=f"10.9/{t.lower()}") for t in ("A", "B", "C")]
    first = write_note(cfg, conn, "r1", date(2026, 11, 8), {}, 3)
    saved = [item("A", doi="10.9/a", added_days_ago=10), item("C", doi="10.9/c", added_days_ago=12)]
    sync_labels(conn, saved, NOW)
    stats = update_past_notes(conn, cfg.vault_root, {"10.9/a": date(2026, 11, 12), "10.9/c": date(2026, 11, 10)},
                              NOW.date())
    text = first.path.read_text()
    added = text.split("## Added to library")[1]
    assert stats.moved == 2 and added.index(f"cand_id: {ids[2]} ") < added.index(f"cand_id: {ids[0]} ")
    assert f"cand_id: {ids[1]} " in text.split("## Added to library")[0]


def test_a_rewrite_is_atomic(tmp_path, monkeypatch):
    cfg = config(tmp_path)
    conn = store(cfg)
    a = add(conn, "A", doi="10.9/a")
    one = _note(cfg, "2026-11-15 Discovery.md", NOTE)
    show(conn, a, 7, doi="10.9/a", note_file=one)
    sync_labels(conn, [item("A", doi="10.9/a")], NOW)

    def boom(src, dst):
        raise OSError("disk full")
    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        update_past_notes(conn, cfg.vault_root, {}, NOW.date())
    assert (cfg.vault_root / one).read_text() == NOTE                    # the old note, whole
    assert pastnotes.ADDED_HEADING == "## Added to library"


def test_a_passed_over_item_moves_out_of_its_callout():
    note = ("## Highest-scored papers triage passed over\n\n"
            "> [!note]- 2 papers triage judged not worth reading, highest score first\n"
            "> - **P** (J, 2026). Lee. [doi.org/10.9/p](https://doi.org/10.9/p) <!-- cand_id: 7 -->\n"
            ">   Why: p. Found by: journal.\n"
            "> - **Q** (J, 2026). Lee. [doi.org/10.9/q](https://doi.org/10.9/q) <!-- cand_id: 8 -->\n"
            ">   Why: q. Found by: journal.\n\n## This run\n\nDates covered: x.\n")
    text, moved, _ = move_items(note, [("10.9/p", date(2026, 11, 16))])
    assert moved == ["10.9/p"]
    assert text.endswith("## Added to library\n\n- **P** (J, 2026). Lee. [doi.org/10.9/p](https://doi.org/10.9/p) "
                         "<!-- cand_id: 7 --> (added 2026-11-16)\n  Why: p. Found by: journal.\n")
    assert ("first\n> - **Q** (J, 2026). Lee. [doi.org/10.9/q](https://doi.org/10.9/q) <!-- cand_id: 8 -->\n"
            ">   Why: q. Found by: journal.\n\n## This run") in text


def test_only_a_zotero_save_moves_a_line_never_a_calibration_tick(tmp_path):
    cfg = config(tmp_path)
    conn = store(cfg)
    a = add(conn, "A", doi="10.9/a")
    b = add(conn, "B", doi="10.9/b")
    one = _note(cfg, "2026-11-15 Discovery.md", NOTE)
    show(conn, a, 7, doi="10.9/a", note_file=one)
    show(conn, b, 7, doi="10.9/b", note_file=one)
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1.0, ?, 't')",
                     [(a, "zotero_save"), (b, "tick")])
    conn.commit()
    stats = update_past_notes(conn, cfg.vault_root, {}, NOW.date())
    text = (cfg.vault_root / one).read_text()
    assert stats.moved == 1 and "**B**" in text.split("## Added to library")[0]
