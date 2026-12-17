"""The weekly note names a corpus database build that skipped records, from the build's run log lines."""

import importlib.util
import sys

from zotwise.config import REPO_ROOT

sys.path.insert(0, str(REPO_ROOT / "scripts"))
_spec = importlib.util.spec_from_file_location("weekly_note", REPO_ROOT / "scripts" / "weekly_note.py")
wn = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wn)

SINCE = "2026-12-14T23:30:00Z"
STEPS = {name: {"status": "ok", "why": ""} for name in wn.STEPS}


def _db(started: str, skipped):
    return {"type": "corpus-db", "started": started, "skipped": skipped}


def test_the_note_says_the_corpus_database_is_incomplete_with_the_keys():
    w = wn.week_of([_db("2026-12-14T23:40:00Z", ["BBBB0002", "CCCC0003"])], SINCE)
    text = wn.note_text(SINCE, SINCE, STEPS, w, {}, [], {}, {}, [])
    assert "corpus database incomplete: 2 skipped (BBBB0002, CCCC0003)" in text
    assert wn.weekly_line(SINCE, SINCE, STEPS, w, 0, {}, {}, "n")["corpus_db_skipped"] == ["BBBB0002", "CCCC0003"]


def test_a_later_complete_build_or_an_older_line_says_nothing():
    later = wn.week_of([_db("2026-12-14T23:40:00Z", ["BBBB0002"]), _db("2026-12-15T00:40:00Z", [])], SINCE)
    older = wn.week_of([_db("2026-12-07T23:40:00Z", ["BBBB0002"])], SINCE)
    for w in (later, older):
        assert "corpus database incomplete" not in wn.note_text(SINCE, SINCE, STEPS, w, {}, [], {}, {}, [])
        assert "corpus_db_skipped" not in wn.weekly_line(SINCE, SINCE, STEPS, w, 0, {}, {}, "n")


def test_the_builds_own_line_is_read_against_the_weekly_runs_start(tmp_path):
    # The writer's `started` and the weekly run's start (weekly_run.sh's STARTED) are compared as strings: the
    # line the build itself writes, not a hand-written one, must fall inside the week it was written in.
    import json
    import time
    from types import SimpleNamespace
    from zotwise.db.build import _log_skipped
    since = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - 2))
    _log_skipped(SimpleNamespace(data_dir=tmp_path), ["BBBB0002"])
    lines = [json.loads(x) for x in (tmp_path / "run_log.jsonl").read_text().splitlines()]
    w = wn.week_of(lines, since)
    assert "corpus database incomplete: 1 skipped (BBBB0002)" in wn.note_text(since, since, STEPS, w, {}, [], {}, {},
                                                                               [])
    # A weekly run that started after the build: not this week's.
    later = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() + 60))
    assert "corpus database incomplete" not in wn.note_text(later, later, STEPS, wn.week_of(lines, later), {}, [],
                                                            {}, {}, [])
