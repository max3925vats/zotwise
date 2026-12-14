"""The app as it renders, not only its source text: the page is loaded in headless Chrome with a recorded status
snapshot (synthetic values in the shape of today's `zotwise control status --json`) and checked for what the
dashboard, History, the menu bar and the notification say. Skipped where no Chrome or Chromium is installed."""

import copy
import json
from pathlib import Path
from typing import Any, Dict

import pytest

from app_render import FIXTURES, calls, chrome, render, text_of, tips

pytestmark = pytest.mark.skipif(chrome() is None, reason="no Chrome or Chromium to render the app with")


@pytest.fixture(scope="module")
def snap() -> Dict[str, Any]:
    return json.loads((FIXTURES / "status.json").read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def dom() -> str:
    return render()


def _idle(snap: Dict[str, Any]) -> Dict[str, Any]:
    """The snapshot with nothing running: no control job, no lock held."""
    s = copy.deepcopy(snap)
    s["jobs"]["value"] = []
    s["locks"]["value"] = {"library": None, "discovery": None, "legacy": None}
    return s


def test_the_fixture_is_todays_shape_with_an_outcome_production_writes(snap: Dict[str, Any]) -> None:
    sunday = snap["last_runs"]["value"]["sunday"]
    assert sunday["outcome"] == "ok" and sunday["parts"]["text"].startswith("feeds ok · ")
    assert "waiting_for_triage" in snap["discovery"]["value"]
    assert "waiting_for_triage_about" not in snap["discovery"]["value"]


def test_history_gives_the_discovery_run_in_parts_with_no_older_note(dom: str) -> None:
    runs = text_of(dom, "h-runs")
    assert "feeds ok · triage stopped at 72 of 310" in runs and "no note" in runs
    assert "running, or stopped without an outcome" not in runs
    # The run wrote no note, so its Open note is greyed out and says why; its own log is known.
    assert "This run wrote no note" in tips(dom)


def test_the_corpus_panel_shows_the_queue_itself_and_the_held_pile_by_name(dom: str) -> None:
    corpus = text_of(dom, "p-corpus")
    assert "3,668 waiting for triage" in corpus and "about" not in corpus
    assert "held out of weekly triage" in corpus and "held for explore" not in corpus
    assert "Look-back, Nov to Dec 2026" in tips(dom)
    assert "last successful render" in corpus


def test_the_usage_panel_gives_the_readings_age_source_and_cap(dom: str) -> None:
    usage = text_of(dom, "p-usage")
    assert "read 8 h ago from a map log" in usage
    assert "over the ingest weekly cap" in usage
    # The 5-hour window reset after the reading: a new window, not a missing reading.
    assert "reset since the reading" in usage


def test_idle_tray_and_notification_say_how_old_and_whose_cap(snap: Dict[str, Any]) -> None:
    got = calls(render(_idle(snap)))
    # The title is short: the age, and "!" for a reading over the ingest weekly cap.
    assert got["tray"] and got["tray"][-1] == "idle, week 80%! (8 h ago)"
    over = [n for n in got["notify"] if n.startswith("Weekly usage")]
    assert over and "ingest at the default caps" in over[0]


def test_a_weekly_block_without_an_end_is_not_running_once_its_lock_and_job_are_gone(snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    s["last_runs"]["value"]["weekly"].update({"ended": None, "outcome": None, "note": None})
    dom = render(s)
    assert "Idle." in text_of(dom, "now")
    assert "running or stopped" in text_of(dom, "h-runs")
    # While the library lock is held, the same block is the running weekly run.
    s["locks"]["value"]["library"] = {"holder": "pid 4242 weekly run", "since": "2026-12-08T18:30-05:00"}
    assert "Weekly run" in text_of(render(s), "now")


def test_the_page_carries_no_path_of_this_machine(dom: str) -> None:
    assert str(Path.home()) not in dom
