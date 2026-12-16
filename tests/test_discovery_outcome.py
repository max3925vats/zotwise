"""A discovery run's outcome is given in parts: the feeds, the triage and the note, each on its own, so "ok" for
the feeds never reads as the whole run done. Every screen (the run's last line, discovery status, control status,
the notification, the app) builds its words from this one function."""

from zotwise.discovery.outcome import run_outcome


def test_feeds_ok_with_no_triage_record_is_not_finished_only_while_the_run_lives() -> None:
    # The row the feeds stage writes, before triage and the note: while the run holds its lock (or waits for
    # usage) triage is not finished yet.
    out = run_outcome("ok", {"total": {"items": 10}}, live=True)
    assert out["feeds"] == "ok" and out["triage"] == "not finished" and out["note"] is None
    assert out["text"] == "feeds ok · triage not finished · no note"
    # Once nothing holds it, the run was killed or stopped before triage wrote its record: stopped, never
    # "not finished" for days.
    out = run_outcome("ok", {"total": {"items": 10}}, live=False)
    assert out["triage"] == "stopped" and out["text"] == "feeds ok · triage stopped · no note"


def test_a_run_killed_in_triage_shows_how_far_triage_got() -> None:
    assert run_outcome("ok", {}, triaged_now=72, live=True)["text"] == \
        "feeds ok · triage not finished (72 triaged) · no note"
    assert run_outcome("ok", {}, triaged_now=72, live=False)["text"] == \
        "feeds ok · triage stopped (72 triaged) · no note"


def test_a_triage_stopped_at_a_cap_says_how_far_of_how_many_and_why() -> None:
    counts = {"triage": {"code": 3, "stopped": "usage cap: 5-hour 91% over 90%", "triaged": 72, "due_after": 238}}
    out = run_outcome("ok", counts)
    assert out["triage"] == "stopped" and out["triaged"] == 72 and out["of"] == 310
    assert out["text"] == "feeds ok · triage stopped at 72 of 310 (usage cap: 5-hour 91% over 90%) · no note"


def test_a_skipped_triage_gives_the_short_reason() -> None:
    counts = {"triage": {"code": 0, "stopped": "", "triaged": 0, "due_after": 300,
                         "skipped": "Triage skipped: weekly usage 80% (cap 60%); the candidates wait for the next "
                                    "discovery run"},
              "note": {"file": "Discovery/2026-12-13 Discovery.md", "name": "2026-12-13 Discovery"}}
    out = run_outcome("ok", counts)
    assert out["triage"] == "skipped" and out["note"] == "Discovery/2026-12-13 Discovery.md"
    assert out["text"] == "feeds ok · triage skipped (weekly usage 80% (cap 60%)) · note 2026-12-13 Discovery"


def test_a_whole_run_names_its_note() -> None:
    counts = {"triage": {"code": 0, "stopped": "", "triaged": 310, "due_after": 0},
              "note": {"file": "Discovery/2026-12-13 Discovery.md", "name": "2026-12-13 Discovery", "read": 12}}
    out = run_outcome("ok", counts)
    assert out["triage"] == "done" and out["triaged"] == 310
    assert out["text"] == "feeds ok · triage done (310 triaged) · note 2026-12-13 Discovery"


def test_a_triage_that_ended_with_an_error_code_is_not_done() -> None:
    out = run_outcome("ok", {"triage": {"code": 2, "stopped": "the `claude` command is not on PATH", "triaged": 0,
                                        "due_after": 40}})
    assert out["triage"] == "stopped"
    assert out["text"].startswith("feeds ok · triage stopped at 0 of 40 (the `claude` command is not on PATH)")


def test_failed_feeds_are_named() -> None:
    out = run_outcome("failed: journal, topic", {})
    assert out["feeds"] == "failed: journal, topic"
    assert out["text"].startswith("feeds failed (journal, topic) · ")


def test_an_old_row_without_triage_numbers_still_reads() -> None:
    # Rows written before the numbers were recorded carry only the code and the reason.
    out = run_outcome("ok", {"triage": {"code": 3, "stopped": "usage cap: weekly"}})
    assert out["text"] == "feeds ok · triage stopped (usage cap: weekly) · no note"
    out = run_outcome("ok", {"triage": {"code": 0, "stopped": ""}, "note": {"file": "D/x.md"}})
    assert out["text"] == "feeds ok · triage done · note x"


def test_a_run_still_fetching_its_feeds_is_the_last_run_on_the_status_screen(tmp_path) -> None:
    # A real run writes its `runs` row only when its feeds end; until then it holds its locks, and the status line
    # names it, not the previous run.
    import json
    import os
    from zotwise.discovery.status import last_run_line
    from zotwise.discovery.store import open_store, store_path
    from zotwise.lock import lock_path
    data = tmp_path / "data"
    conn = open_store(store_path(data))
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("20261207T110000Z-discovery-run", "run", "2026-12-07T11:00:00+00:00", "2026-12-07T11:30:00+00:00",
                  "ok", json.dumps({"triage": {"triaged": 5, "due_after": 0}})))
    conn.commit()
    assert "feeds ok · triage done (5 triaged)" in last_run_line(conn, data)
    # A collect-only run holding the lock is not the weekly run.
    lock_path(data, "discovery").write_text(f"pid {os.getppid()} discovery run 20261214T020000Z-discovery-collect\n")
    assert "feeds ok · triage done (5 triaged)" in last_run_line(conn, data)
    lock_path(data, "discovery").write_text(f"pid {os.getppid()} discovery run 20261214T110000Z-discovery-run\n")
    line = last_run_line(conn, data)
    assert line.endswith("feeds running · triage not started · no note"), line
    assert "2026-12-14" in line
    assert run_outcome(None, {})["text"] == "feeds running · triage not started · no note"


def test_a_row_with_no_outcome_is_a_run_in_its_feeds_while_it_lives_and_stopped_before_them_after() -> None:
    # A real run writes its row at its start with an empty outcome; the feeds fill it in when they end.
    assert run_outcome("", {}, live=True)["text"] == "feeds running · triage not started · no note"
    out = run_outcome("", {}, triaged_now=0, live=False)
    assert out["feeds"] == "stopped" and out["triage"] == "not started"
    assert out["text"] == "stopped before the feeds finished · triage not started · no note"
