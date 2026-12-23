"""The app as it renders, not only its source text: the page is loaded in headless Chrome with a recorded status
snapshot (synthetic values in the shape of today's `zotwise control status --json`) and checked for what the
dashboard, History, the menu bar and the notification say. Only the tests that render skip where no Chrome or
Chromium is installed (and fail instead where ZOTWISE_REQUIRE_CHROME is set, as in CI)."""

import copy
import html
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from html.parser import HTMLParser
from typing import Any, Dict, List, Optional, Tuple

import pytest

from app_render import FIXTURES, _ById, calls, render, text_of, tips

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
    # Every task's caps, every schedule (the nightly collect too), the waiting runs, and the schema in force.
    from zotwise.control.status import STATUS_SCHEMA
    from zotwise.launch_agents import AGENTS, NIGHTLY
    from zotwise.usage_caps import TASKS
    assert set(snap["usage"]["value"]["caps"]) == set(TASKS) and set(snap["usage"]["value"]["over"]) == set(TASKS)
    assert set(snap["schedules"]["value"]) == {a[0] for a in AGENTS} | {NIGHTLY[0]}
    assert {"on", "last"} <= set(snap["schedules"]["value"][NIGHTLY[0]])
    assert snap["last_runs"]["value"]["waiting"] == []
    assert snap["schema"] == STATUS_SCHEMA


def test_history_gives_the_discovery_run_in_parts_with_no_older_note(dom: str) -> None:
    runs = text_of(dom, "h-runs")
    assert "feeds ok · triage stopped at 72 of 310" in runs and "no note" in runs
    assert "running, or stopped without an outcome" not in runs
    # The run wrote no note, so its Open note is greyed out and says why; its own log is known.
    assert "This run wrote no note" in tips(dom)


def test_the_corpus_card_has_its_three_labelled_rows(dom: str) -> None:
    library = text_of(dom, "corpus-library")
    assert library.startswith("Library") and "412 extracted" in library and "3 on hold" in library
    # Waiting carries the Zotero snapshot's age; the weekly run's cap is on hover.
    assert "28 waiting · 20 h ago" in library
    assert "The next Scheduled ingest takes up to 40 of them." in tips(dom)
    nxt = text_of(dom, "corpus-next")
    assert nxt.startswith("Next model work") and "uses your usage" not in nxt
    # concepts failed in this snapshot: n/a, with the reason on hover, never 0.
    assert "n/a summaries due" in nxt and "n/a equations due" in nxt and "merges to review" not in nxt
    assert "Not returned: LibraryError" in tips(dom)
    disc = text_of(dom, "corpus-discovery")
    assert disc.startswith("Discovery, to triage")
    assert "3,668 weekly" in disc and "705 explore" in disc and "5,120 backlog" in disc
    assert "3 added to Zotero from ticks" in disc
    # Side by side, never added up.
    assert f"{3668 + 705 + 5120:,}" not in disc and f"{3668 + 705 + 5120}" not in disc
    # Each pile's rule on hover.
    from zotwise.control.describe import DESCRIBE
    for key in ("discovery.waiting_for_triage", "discovery.lookback_to_triage", "discovery.backlog_to_triage"):
        assert DESCRIBE[key] in tips(dom), key
    assert 'Pulled by the old two-year look-back: the explore run "Look-back, Nov to Dec 2026".' in tips(dom)
    # The pile is named explore on screen; the old name stays only in what pulled it, on hover.
    assert "look-back" not in text_of(dom, "p-corpus")


def test_the_corpus_card_footer_gives_three_ages_outside_more(dom: str) -> None:
    foot = text_of(dom, "corpus-foot")
    assert foot.startswith("Built ") and " · Rendered " in foot and foot.endswith(" · Zotero read 20 h ago")
    assert "Built" not in text_of(dom, "corpus-more")


def test_the_corpus_cards_more_holds_the_rest_and_the_store_line(dom: str) -> None:
    more = text_of(dom, "corpus-more")
    for words in ("refused, not extracted", "refused, extracted (any version)", "on a fallback model",
                  "184 Reference papers discovery ignores", "212 candidates without an identifier",
                  "hubs unplaced"):
        assert words in more, words
    # The explore part is an element of its own, so the text reader puts a space before the closing bracket.
    assert text_of(dom, "corpus-store").replace(" )", ")") == "Store 24,310 (weekly 4,790 · backlog 7,412 · explore 11,104)"
    # The separate look-back pile line is gone (it repeated the explore part); its hover moved onto that part.
    assert "look-back pile" not in dom and "look-back" not in more
    explore = re.search(r'id="corpus-store"[^>]*>.*?<span data-tip="([^"]*)">explore 11,104</span>', dom)
    assert explore, "the store line's explore part has its own hover"
    assert 'They belong to the explore run "Look-back, Nov to Dec 2026".' in html.unescape(explore.group(1))
    assert "2,436 above the bar." in explore.group(1)
    hover = tips(dom)
    assert "1,830 seen records." in hover and "The file is 412.6 MB." in hover
    assert "236.4 MB free inside it, which Compact discovery store gives back." in hover
    # The weekly queue is in its row, not repeated under More.
    assert "waiting for triage" not in more


def test_merges_show_in_next_model_work_only_when_some_wait_and_open_history(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["concepts"] = {"ok": True, "value": {"summaries_due": 12, "summaries_refused": 0, "equations_due": 5,
                                           "null_equations": 0, "equations_stored": 30,
                                           "equations_no_page_or_pdf": 0, "merges_pending": 4}}
    dom = render(status=s, steps="""
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(200);
  [...document.querySelectorAll('#corpus-next button')].find((b) => b.textContent === '4 merges to review').click();
  await wait(200);
  window.__calls.tab = document.querySelector('[data-tab][aria-current="page"]')?.dataset.tab;
""")
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    assert got["tab"] == "history"
    nxt = text_of(dom, "corpus-next")
    assert "12 summaries due" in nxt and "5 equations due" in nxt
    s["concepts"]["value"]["merges_pending"] = 0
    assert "merges to review" not in text_of(render(status=s), "corpus-next")


def test_with_zotero_closed_waiting_shows_its_age_and_no_error(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["corpus"]["value"]["papers"]["inventory_age_hours"] = 52.0
    # A closed Zotero: the check prints nothing and exits 0, as production does.
    dom = render(status=s, inventory="")
    got = calls(dom)
    assert "28 waiting · 2 days ago" in text_of(dom, "corpus-library")
    assert "Zotero read 2 days ago" in text_of(dom, "corpus-foot")
    assert text_of(dom, "banner") == "" and text_of(dom, "sync-text").startswith("updated")
    assert "Could not refresh" not in text_of(dom, "p-corpus")
    # The check ran, before the first status read, and never opened Zotero.
    spawned = [" ".join(c) for c in got["spawned"]]
    first_check = next(i for i, c in enumerate(spawned) if "zotero inventory --if-changed" in c)
    first_status = next(i for i, c in enumerate(spawned) if "control status" in c)
    assert first_check < first_status
    assert not any(c.startswith("/usr/bin/open") for c in spawned)


def test_a_snapshot_check_still_running_is_not_started_again(snap: Dict[str, Any]) -> None:
    # Every check after the first takes a second; three refreshes come while one runs.
    dom = render(inventory_ms=1000, steps="""
  for (let i = 0; i < 3; i++) { document.dispatchEvent(new Event("visibilitychange")); await wait(20); }
  await wait(1100);
""")
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    checks = [c for c in got["spawned"] if "inventory" in c]
    statuses = [c for c in got["spawned"] if "status" in c]
    # The one at start and one for the three refreshes; each refresh still reads the status.
    assert len(checks) == 2, checks
    assert len(statuses) >= 4, statuses


def test_the_corpus_panel_gives_the_hubs_placed_by_meaning_beside_the_unplaced(dom: str) -> None:
    corpus = text_of(dom, "p-corpus")
    assert "3placedbymeaning4hubsunplaced" in corpus.replace(" ", "")


def test_the_usage_panel_gives_the_readings_age_source_and_cap(dom: str) -> None:
    usage = text_of(dom, "p-usage")
    assert "from a map log last written 8 h ago" in usage
    assert "over the ingest weekly cap" in usage
    # The 5-hour window reset after the reading: a new window, not a missing reading.
    assert "reset since the reading" in usage


def test_idle_tray_and_notification_say_how_old_and_whose_cap(snap: Dict[str, Any]) -> None:
    got = calls(render(_idle(snap)))
    # The title is short: the age, and "!" for a reading over the ingest weekly cap.
    assert got["tray"] and got["tray"][-1] == "idle, week 80%! (8 h ago)"
    over = [n for n in got["notify"] if n.startswith("Weekly usage")]
    assert over and "ingest at the default caps" in over[0]


def _local(hours_ago: float) -> str:
    """A weekly log time, `hours_ago` before now, as the status carries it."""
    return (datetime.now() - timedelta(hours=hours_ago)).strftime("%Y-%m-%d %H:%M:%S")


def test_a_weekly_block_without_an_end_is_not_running_once_its_lock_and_job_are_gone(snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    # A block from before the script named its process: the lock and the age decide.
    s["last_runs"]["value"]["weekly"].update({"started": _local(2), "ended": None, "outcome": None, "note": None,
                                              "state": "unknown"})
    s["last_runs"]["value"]["waiting"] = []
    dom = render(s)
    # No lock, no job and no wait in its log: the run was stopped.
    assert "Idle." in text_of(dom, "now")
    assert "running or stopped" in text_of(dom, "h-runs")
    # While one of its own steps holds the library lock, the same block is the running weekly run.
    since = "2026-12-08T18:30-05:00"
    s["locks"]["value"]["library"] = {"holder": "pid 4242 ingest run 20261208T183005Z", "since": since}
    assert "Scheduled ingest" in text_of(render(s), "now")
    # Any other holder of the library lock is that holder, not the weekly run.
    s["locks"]["value"]["library"] = {"holder": "pid 4242 ask eval v1", "since": since}
    now = text_of(render(s), "now")
    # Named in the words a job of it would have, started in a terminal.
    assert now == "Running the ask eval"
    # A block a week old is a dead run's, whatever holds the lock now: a hand ingest is that ingest. A zotwise that
    # gives the state says "stopped" past two days; the app's own age rule is for one that gives none.
    s["last_runs"]["value"]["weekly"].update({"started": _local(7 * 24), "state": None})
    s["locks"]["value"]["library"] = {"holder": "pid 4242 ingest run 20261208T183005Z", "since": since}
    assert text_of(render(s), "now") == "Extracting papers"


def test_a_weekly_block_whose_process_is_gone_reads_stopped_with_its_last_line_and_the_fix(
        snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    s["last_runs"]["value"]["waiting"] = []
    s["last_runs"]["value"]["weekly"].update({
        "started": _local(3), "ended": None, "outcome": "stopped (no end line)", "note": None, "state": "stopped",
        "pid": 4242, "last_line_at": _local(2.5), "fix": "scripts/weekly_run.sh --now"})
    # A hand ingest holding the lock is that ingest, not the dead weekly run.
    s["locks"]["value"]["library"] = {"holder": "pid 4343 ingest run 20261208T183005Z",
                                      "since": "2026-12-08T18:30-05:00"}
    dom = render(s)
    assert text_of(dom, "now") == "Extracting papers"
    runs = text_of(dom, "h-runs")
    assert "stopped (no end line), last line" in runs and "run scripts/weekly_run.sh --now" in runs
    # A live process is the running weekly run, between its steps too, when no lock is held.
    s = _idle(snap)
    s["last_runs"]["value"]["waiting"] = []
    s["last_runs"]["value"]["weekly"].update({"started": _local(1), "ended": None, "outcome": None, "note": None,
                                              "state": "running", "pid": 4242, "fix": None})
    assert "Scheduled ingest" in text_of(render(s), "now")


def test_a_weekly_run_stopped_by_a_signal_gives_the_fix(snap: Dict[str, Any]) -> None:
    # It wrote its end line, so it reads ended; nothing resumes it, so the command that runs it again shows too.
    s = _idle(snap)
    s["last_runs"]["value"]["waiting"] = []
    s["last_runs"]["value"]["weekly"].update({
        "started": _local(3), "ended": _local(2.5), "outcome": "stopped (SIGTERM)", "note": None, "state": "ended",
        "pid": 4242, "last_line_at": _local(2.5), "fix": "scripts/weekly_run.sh --now"})
    runs = text_of(render(s), "h-runs")
    assert "stopped (SIGTERM)" in runs and "run scripts/weekly_run.sh --now" in runs, runs


_STOP = """
  document.querySelector('#now .btn.danger').click();
  await wait(200);
"""


@pytest.mark.parametrize("action, said", [
    ("weekly_run.now", "writes its note and a notification saying it was stopped"),
    ("discovery_run.now", "writes no note and no notification")])
def test_the_stop_dialog_says_what_a_stopped_scheduled_run_writes(snap: Dict[str, Any], action: str,
                                                                  said: str) -> None:
    s = copy.deepcopy(snap)
    s["jobs"]["value"][0]["action"] = action
    dom = render(s, steps=_STOP)
    assert "stepError" not in calls(dom), calls(dom).get("stepError")
    assert said in text_of(dom, "dlg-in")


def test_a_scheduled_run_waiting_for_usage_is_waiting_not_idle(snap: Dict[str, Any]) -> None:
    # The weekly run lets go of its lock while it waits for the 5-hour window: its log's waiting line, carried
    # in the status, is what tells the app it is still going.
    s = _idle(snap)
    s["last_runs"]["value"]["weekly"].update({"ended": None, "outcome": None, "note": None})
    s["last_runs"]["value"]["waiting"] = [{"run": "weekly run", "since": "2026-12-08T19:40-05:00",
                                           "until": "2026-12-08T21:12-05:00", "kind": "usage",
                                           "message": "5-hour 95% >= 90%, sleeping until 21:12 EST",
                                           "log": "/home/example/zotwise/data/weekly_run.log"}]
    got = render(s)
    now = text_of(got, "now")
    assert "Waiting for usage (Scheduled ingest)" in now and "Idle." not in now
    tray = calls(got)["tray"]
    assert tray and tray[-1].startswith("Waiting for usage")
    # The weekly script waiting at its start for another run's library lock: waiting for a lock, not for usage.
    s["last_runs"]["value"]["waiting"] = [{"run": "weekly run", "since": "2026-12-08T18:31-05:00",
                                           "until": "2026-12-08T20:31-05:00", "kind": "lock",
                                           "message": "the library lock is held (pid 4242 ingest)",
                                           "log": "/home/example/zotwise/data/weekly_run.log"}]
    now = text_of(render(s), "now")
    assert "Waiting for a lock (Scheduled ingest)" in now and "Idle." not in now and "usage" not in now
    # A backlog triage giving way to the weekly run: running, with no time to give, and no wait for usage.
    s["last_runs"]["value"]["waiting"] = [{"run": "auto run", "since": "2026-12-08T19:40-05:00", "until": None,
                                           "kind": "weekly_run", "message": "a weekly run is in progress (started "
                                           "2026-12-08 18:30, pid 4242); waiting for it to end",
                                           "log": "/home/example/zotwise/data/auto_run.log"}]
    now = text_of(render(s), "now")
    assert "Waiting for the scheduled ingest (Batched run)" in now and "Idle." not in now and "usage" not in now


def test_a_status_of_an_older_schema_asks_for_a_newer_zotwise(snap: Dict[str, Any]) -> None:
    # The status keys were renamed under a new schema number: the app must notice an older zotwise, not read
    # its keys as missing numbers.
    assert "needs a newer zotwise" not in text_of(render(snap), "banner")
    old = copy.deepcopy(snap)
    old["schema"] = 1
    assert "needs a newer zotwise" in text_of(render(old), "banner")


def test_the_page_carries_no_path_of_this_machine(dom: str) -> None:
    assert str(Path.home()) not in dom


def test_a_skipped_doctor_check_is_neither_ok_nor_a_thing_to_fix() -> None:
    # `doctor --no-zotero` marks the Zotero checks skipped: the setup list must not count them as problems, and
    # must not show them as passed either.
    doctor = json.loads((FIXTURES / "doctor.json").read_text(encoding="utf-8"))
    checks = [dict(c, status="ok") for c in doctor["checks"] if c["name"] != "zotero"]
    checks.append({"status": "skipped", "name": "zotero", "detail": "not checked (--no-zotero)", "fix": ""})
    dom = render(settings={"setupDone": False}, doctor={**doctor, "checks": checks})
    text = text_of(dom, "s-checks")
    assert "All checks pass" in text and "to fix" not in text


def test_a_config_key_left_commented_reads_as_the_value_in_force() -> None:
    # api_usd_cap_per_run is commented out in the template, so `config show` gives it no value and no template
    # value, only the value the code runs with; the page's dollar-cap check and its field prefills read that.
    config = json.loads((FIXTURES / "config.json").read_text(encoding="utf-8"))
    cap = next(k for k in config["keys"] if k["key"] == "api_usd_cap_per_run")
    assert cap["value"] is None and cap["template_value"] is None and cap["in_force"] == 20
    page = (FIXTURES.parents[2] / "app" / "zotwise.html").read_text(encoding="utf-8")
    body = re.search(r"function configValue\(key\) \{(.*?)\}\n", page)
    assert body is not None and "in_force" in body.group(1)


# The review before a start, run on the page: open the task, choose the Batch API, press Run.

_OPEN_TASK = """
  document.querySelector('[data-tab="control"]').click();
  await wait(300);
  set(document.querySelector('#ctl-q'), %(query)s);
  await wait(200);
  document.querySelector('[data-card="%(name)s"] .foot button:last-child').click();
  await wait(200);
  const form = document.querySelector('#dlg-in');
  for (const [k, v] of Object.entries(%(params)s)) set(form.querySelector(`[data-param="${k}"]`), v);
  %(extra)s
  [...form.querySelectorAll('button')].find((b) => b.textContent === 'Run...').click();
  await wait(600);
"""


def _review(name: str, query: str, params: Dict[str, str], extra: str = "",
            config: Optional[Dict[str, Any]] = None, plan: Optional[Dict[str, Any]] = None,
            foreground: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    dom = render(steps=_OPEN_TASK % {"name": name, "query": json.dumps(query), "params": json.dumps(params),
                                     "extra": extra}, config=config, plan=plan, foreground=foreground)
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    starts = [c for c in got["spawned"] if "control" in c and "start" in c]
    return {"starts": starts, "dialog": text_of(dom, "dlg-in")}


@pytest.mark.parametrize("name, query, extra", [("discovery.triage", "judge the due", {"limit": "10"}),
                                                ("explore.triage", "triage an explore", {"name": "MM"})])
def test_a_batch_api_triage_start_gets_its_dollar_field_and_is_checked_with_the_batch_allowed(name, query, extra):
    got = _review(name, query, {**extra, "route": "batch_api"})
    assert "A dollar limit is needed" not in got["dialog"]
    assert len(got["starts"]) == 1, got
    words = " ".join(got["starts"][0])
    assert f"start {name}" in words and "usd_total=20" in words and "--allow-batch" in words


def test_a_fallback_to_the_batch_api_counts_as_a_paid_start_and_its_main_route_is_the_subscription():
    # The route menu is left at its empty option, "your subscription", as a person leaves it: the menu has no
    # option whose value is "subscription", so the page itself must send that route.
    got = _review("backlog.triage", "backlog", {"limit": "10", "fallback": "batch_api", "usd_cap": "5"})
    assert len(got["starts"]) == 1, got
    words = got["starts"][0]
    assert "--allow-batch" in words and "fallback=batch_api" in words and "route=subscription" in words
    assert "at a usage limit the rest goes to the Anthropic Batch API" in got["dialog"]
    assert "up to the $5 you set" in got["dialog"]


def _config_with(**values: Any) -> Dict[str, Any]:
    config = json.loads((FIXTURES / "config.json").read_text(encoding="utf-8"))
    for k in config["keys"]:
        if k["key"] in values:
            k["value"] = k["in_force"] = values[k["key"]]
    return config


def test_a_subscription_triage_counts_as_paid_when_config_falls_back_to_the_batch_api():
    got = _review("discovery.triage", "judge the due", {"limit": "10"},
                  config=_config_with(triage_fallback="batch_api"))
    assert len(got["starts"]) == 1, got
    words = got["starts"][0]
    assert "--allow-batch" in words and "route=subscription" in words
    assert "I understand" in got["dialog"]
    assert "triage_fallback" in got["dialog"] and "at a usage limit" in got["dialog"]
    # With the fallback off in config, the same start is subscription work, with no Batch API permission.
    plain = _review("discovery.triage", "judge the due", {"limit": "10"})
    assert len(plain["starts"]) == 1 and "--allow-batch" not in plain["starts"][0]
    assert "route=subscription" in plain["starts"][0] and "I understand" not in plain["dialog"]
    # A dollar number means nothing on the subscription, so the prefilled one is not sent.
    assert not any(w.startswith("usd_total=") for w in plain["starts"][0]), plain["starts"][0]
    # With the config fallback on, the Batch API may be used, so the dollar limit goes with the start.
    assert any(w.startswith("usd_total=") for w in words), words


@pytest.mark.parametrize("name, query, key", [("ingest", "papers due from Zotero", "extract_fallback"),
                                               ("summaries", "concept summaries", "summary_fallback"),
                                               ("equations.fill", "empty equations", "equations_fallback")])
def test_an_extraction_summaries_or_equations_start_follows_its_config_fallback(name, query, key):
    # Switched on in Settings, the step's fallback sends what a usage limit left to the Batch API from an app start
    # too, so the start is paid: the red dialog naming the key, the Batch API allowed and the dollar limit sent.
    got = _review(name, query, {"limit": "5"}, config=_config_with(**{key: "batch_api"}))
    # The red dialog also shows the dry-run twin's report, a start of its own; the start reviewed is this one.
    own = [c for c in got["starts"] if c[c.index("start") + 1] == name]
    assert len(own) == 1, got
    words = own[0]
    assert "--allow-batch" in words and "route=subscription" in words, words
    assert any(w.startswith("usd_total=") for w in words), words
    assert "I understand" in got["dialog"] and key in got["dialog"] and "at a usage limit" in got["dialog"]
    # Switched off, the same start is subscription work with nothing that could spend.
    plain = _review(name, query, {"limit": "5"}, config=_config_with(**{key: "none"}))
    assert len(plain["starts"]) == 1, plain
    assert "--allow-batch" not in plain["starts"][0] and "I understand" not in plain["dialog"]
    assert not any(w.startswith("usd_total=") for w in plain["starts"][0]), plain["starts"][0]


def test_the_review_reads_config_again_so_a_hand_edit_while_the_app_is_open_counts():
    # Settings reads config.toml first, with the fallback off; then config.toml is edited by hand to turn it on.
    edited = _config_with(triage_fallback="batch_api")
    first = _OPEN_SETTINGS + "window.__fixtures.config = %s;\n" % json.dumps(edited)
    dom = render(steps=first + _OPEN_TASK % {"name": "discovery.triage", "query": json.dumps("judge the due"),
                                             "params": json.dumps({"limit": "10"}), "extra": ""},
                 config=_config_with(triage_fallback="none"))
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    starts = [c for c in got["spawned"] if "control" in c and "start" in c]
    assert len(starts) == 1 and "--allow-batch" in starts[0], starts
    assert "triage_fallback" in text_of(dom, "dlg-in")


def test_a_config_paid_start_names_the_config_cap_not_a_limit_it_never_asked_for():
    tick = 'form.querySelector("[data-allow-batch]").checked = true;'
    got = _review("discovery_run.now", "discovery run", {}, extra=tick)
    assert len(got["starts"]) == 1 and "--allow-batch" in got["starts"][0], got
    assert "the dollar limit you set" not in got["dialog"]
    assert "api_usd_cap_per_run ($20)" in got["dialog"]


def test_a_batch_api_trial_sends_the_dollar_limit_it_was_given():
    got = _review("discovery.triage_trial", "several configurations",
                  {"limit": "10", "route": "batch_api", "usd_total": "4"})
    assert "A dollar limit is needed" not in got["dialog"]
    assert len(got["starts"]) == 1 and "--allow-batch" in got["starts"][0], got
    assert "usd_total=4" in " ".join(got["starts"][0]) and "$4" in got["dialog"]


def test_a_one_off_backlog_cap_above_the_config_cap_starts_with_a_red_warning():
    got = _review("backlog.triage", "backlog", {"limit": "10", "route": "batch_api", "usd_cap": "45"})
    assert "A dollar limit is needed" not in got["dialog"]
    assert len(got["starts"]) == 1 and "usd_cap=45" in " ".join(got["starts"][0])
    assert "above api_usd_cap_per_run ($20)" in got["dialog"]


def test_concept_names_are_one_per_line_so_a_multi_word_name_stays_whole():
    got = _review("summaries", "concept summaries", {"limit": "5",
                                                      "concepts": "protein A chromatography\nion exchange, salt\n\n"})
    assert len(got["starts"]) == 1, got
    words = got["starts"][0]
    assert "concepts=protein A chromatography" in words and "concepts=ion exchange, salt" in words
    assert sum(w.startswith("concepts=") for w in words) == 2
    # The form itself says so, before Run is pressed.
    opened = _OPEN_TASK.split("[...form.querySelectorAll")[0] % {"name": "summaries", "query": '"concept summaries"',
                                                                 "params": "{}", "extra": ""}
    dom = render(steps=opened)
    assert "concepts (one per line)" in text_of(dom, "dlg-in")


# The Settings page: the Batch API fallbacks as switches and the refusal-fallback model lists, each saved through
# `config set --apply`, so the same checks as loading config.toml refuse a bad value.

_OPEN_SETTINGS = """
  document.querySelector('[data-tab="settings"]').click();
  await wait(300);
"""


def _settings(steps: str) -> Dict[str, Any]:
    dom = render(steps=_OPEN_SETTINGS + steps)
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    sets = [c[c.index("set") + 1:] for c in got["spawned"] if "config" in c and "set" in c]
    return {"sets": sets, "text": text_of(dom, "settings-body")}


def test_settings_show_each_batch_api_fallback_as_a_switch_saved_with_apply():
    got = _settings("""
  const box = document.querySelector('[data-fallback="summary_fallback"] input');
  box.checked = true; box.dispatchEvent(new Event("change", { bubbles: true }));
  await wait(300);
""")
    for key in ("extract_fallback", "summary_fallback", "equations_fallback", "triage_fallback"):
        assert key in got["text"]
    assert ["summary_fallback", "batch_api", "--apply"] in got["sets"]
    assert "after a real usage limit" in got["text"] and "api_usd_cap_per_run" in got["text"]
    # The switch governs the one-off starts from the app too, which then ask for a dollar limit; auto runs and the
    # weekly and discovery runs started here ignore it unless they are let use the Batch API.
    assert "starts from this app alike" not in got["text"]
    assert "one-off ingest, summaries, equations and triage starts from this app" in got["text"]
    assert ("Batched runs, Scheduled ingest and Scheduled discovery, started from this app, ignore it: they stop at a usage "
            "limit unless you let them use the Batch API when you start them") in got["text"]


def test_an_auto_run_start_ignores_the_config_fallback():
    # An auto run started from the app on the subscription runs subscription-only whatever extract_fallback says,
    # so its start is not paid and carries no Batch API permission, as the Settings line says.
    got = _review("auto_run.ingest", "extract the papers due, in batches", {},
                  config=_config_with(extract_fallback="batch_api"))
    own = [c for c in got["starts"] if c[c.index("start") + 1] == "auto_run.ingest"]
    assert len(own) == 1, got
    assert "--allow-batch" not in own[0] and "I understand" not in got["dialog"]


def test_a_weekly_run_let_use_the_batch_api_names_the_per_run_cap_it_stops_at():
    tick = 'form.querySelector("[data-allow-batch]").checked = true;'
    got = _review("weekly_run.now", "scheduled ingest", {}, extra=tick)
    assert "stops at the per-run cap, api_usd_cap_per_run ($20)" in got["dialog"], got["dialog"]


def test_settings_edit_a_refusal_model_list_in_order_with_a_free_entry():
    got = _settings("""
  const box = document.querySelector('[data-refusal="consolidate_refusal_models"]');
  set(box.querySelector('select[data-part="model"]'), "claude-opus-5-6");
  set(box.querySelector('select[data-part="effort"]'), "high");
  [...box.querySelectorAll('button')].find((b) => b.textContent === 'Add').click();
  await wait(50);
  set(box.querySelector('input[data-part="free"]'), "claude-newer-6:low");
  [...box.querySelectorAll('button')].find((b) => b.textContent === 'Add').click();
  await wait(50);
  [...box.querySelectorAll('button')].find((b) => b.textContent === 'Save').click();
  await wait(300);
""")
    for key in ("extract_refusal_models", "summary_refusal_models", "equations_refusal_models",
                "consolidate_refusal_models", "triage_refusal_models", "map_refusal_models"):
        assert key in got["text"]
    assert ['consolidate_refusal_models', '["claude-opus-5-6:high","claude-newer-6:low"]', "--apply"] in got["sets"]


def test_settings_save_an_emptied_refusal_list_as_none():
    got = _settings("""
  const box = document.querySelector('[data-refusal="triage_refusal_models"]');
  [...box.querySelectorAll('button')].find((b) => b.textContent === 'Remove').click();
  await wait(50);
  [...box.querySelectorAll('button')].find((b) => b.textContent === 'Save').click();
  await wait(300);
""")
    assert ["triage_refusal_models", "[]", "--apply"] in got["sets"]


def test_an_explore_run_writes_its_note_from_the_app(snap: Dict[str, Any]):
    import inspect
    from zotwise.discovery.explore import report
    # The keys built here are the ones production builds: read from its own dict literal, so a renamed key shows.
    built = set(re.findall(r'"(\w+)": ', inspect.getsource(report.runs_summary)))
    status = json.loads(json.dumps(snap))
    # Every key the status gives an explore run (discovery/explore/report.py runs_summary), `created` included.
    status["discovery"]["value"]["explore_runs"] = [{"name": "MM 2026-12-13", "target": "collection:Multimodal",
                                                     "created": "2026-12-13", "papers": 40, "above_bar": 12,
                                                     "triaged": 10, "read": 3, "to_triage": 2, "note": None}]
    assert set(status["discovery"]["value"]["explore_runs"][0]) == built
    dom = render(status=status, steps="""
  document.querySelector('[data-tab="control"]').click();
  await wait(300);
  [...document.querySelectorAll('.tile')].find((t) => t.textContent.includes('Discovery')).click();
  await wait(300);
  document.querySelector('[data-explore-note="MM 2026-12-13"]').click();
  await wait(300);
  [...document.querySelector('#dlg-in').querySelectorAll('button')].find((b) => b.textContent === 'Run...').click();
  await wait(500);
""")
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    starts = [" ".join(c) for c in got["spawned"] if "control" in c and "start" in c]
    assert any("start explore.note" in s and "name=MM 2026-12-13" in s for s in starts), starts


def test_a_missing_dollar_limit_names_the_field_the_task_has():
    # The one-off backlog triage takes a cap of its own (usd cap), not a total: the fault names that field.
    got = _review("backlog.triage", "backlog", {"limit": "10", "route": "batch_api", "usd_cap": ""})
    assert got["starts"] == [] and "A dollar limit is needed" in got["dialog"]
    assert "needs usd cap" in got["dialog"] and "usd total" not in got["dialog"]


def test_the_review_of_the_weekly_run_shows_its_dry_run_in_the_foreground_not_as_a_job():
    # The dry run shown in the review is the long weekly_run.dry_run: started as a job, its text would never reach
    # the review, and a detached run would be left going.
    # With the Batch API box ticked the start is paid, so the review is the red one that shows the dry run.
    got = _review("weekly_run.now", "scheduled ingest", {}, extra='form.querySelector("[data-allow-batch]").checked = true;')
    dry = [" ".join(c) for c in got["starts"] if "weekly_run.dry_run" in c]
    assert dry and all("--yes" in w and "--foreground" in w for w in dry), got["starts"]


# The foot of Settings: which app and which zotwise, the full hashes and dates on hover.

def _stamped(tmp_path: Path, commit: str) -> Path:
    import sys
    sys.path.insert(0, str(FIXTURES.parents[2] / "scripts"))
    try:
        import app_stamp
    finally:
        sys.path.pop(0)
    out = tmp_path / "index.html"
    app_stamp.stamp(FIXTURES.parents[2] / "app" / "zotwise.html", out, commit, "2026-12-16T13:00:00-05:00")
    return out


def _page_hash() -> str:
    import hashlib
    return hashlib.sha256((FIXTURES.parents[2] / "app" / "zotwise.html").read_bytes()).hexdigest()


def _version_status(snap: Dict[str, Any], loaded: str, commit: str, app_sha256: str = "") -> Dict[str, Any]:
    s = copy.deepcopy(snap)
    s["zotwise"] = {"ok": True, "value": {"version": "0.1.0", "loaded_commit": loaded, "commit": commit,
                                          "behind": loaded != commit, "app_sha256": app_sha256 or _page_hash()}}
    return s


def test_settings_end_with_the_app_build_and_zotwise_commit(snap: Dict[str, Any], tmp_path: Path) -> None:
    same = "1234567" + "a" * 33
    dom = render(_version_status(snap, same, same), steps=_OPEN_SETTINGS, page=_stamped(tmp_path, same))
    line = text_of(dom, "version-line")
    assert line == "App 2026-12-16 (1234567) · zotwise 1234567"
    assert 'id="version-line" class="small muted"' in dom or 'class="small muted" id="version-line"' in dom
    # The full hashes and the date on hover.
    assert same in tips(dom) and "2026-12-16T13:00:00-05:00" in tips(dom)


def test_a_commit_that_leaves_the_page_alone_does_not_ask_to_republish(snap: Dict[str, Any], tmp_path: Path) -> None:
    page, later = "1111111" + "a" * 33, "2222222" + "b" * 33
    # Published at the page's own commit; the repository moved on with commits that did not touch the page.
    dom = render(_version_status(snap, later, later), steps=_OPEN_SETTINGS, page=_stamped(tmp_path, page))
    line = text_of(dom, "version-line")
    assert line == "App 2026-12-16 (1111111) · zotwise 2222222"
    assert 'id="version-line" class="small muted"' in dom or 'class="small muted" id="version-line"' in dom


def test_an_app_whose_page_changed_since_it_was_published_says_to_republish_it(snap: Dict[str, Any],
                                                                               tmp_path: Path) -> None:
    old, now = "1111111" + "a" * 33, "2222222" + "b" * 33
    dom = render(_version_status(snap, now, now, app_sha256="f" * 64), steps=_OPEN_SETTINGS,
                 page=_stamped(tmp_path, old))
    line = text_of(dom, "version-line")
    assert line.startswith("App 2026-12-16 (1111111) · zotwise 2222222") and "republish the app" in line
    # The muted warning colour, never the failure red.
    assert 'class="small warn" id="version-line"' in dom or 'id="version-line" class="small warn"' in dom


def test_the_app_never_asks_to_restart_the_claude_app(snap: Dict[str, Any], tmp_path: Path) -> None:
    # The app reads status from a fresh process each time, which loaded the repository as it is: it can never see
    # a chat server's older code, so it never says to restart the Claude app.
    now = "2222222" + "b" * 33
    dom = render(_version_status(snap, now, now), steps=_OPEN_SETTINGS, page=_stamped(tmp_path, now))
    line = text_of(dom, "version-line")
    assert "restart the Claude app" not in line and "older" not in line
    page = (FIXTURES.parents[2] / "app" / "zotwise.html").read_text(encoding="utf-8")
    assert "restart the Claude app" not in page


def test_an_unstamped_app_says_so_without_a_warning(snap: Dict[str, Any]) -> None:
    dom = render(snap, steps=_OPEN_SETTINGS)
    line = text_of(dom, "version-line")
    assert line.startswith("App not stamped · zotwise 4223e0b") and "republish" not in line


# The check before a start answers as production does: the command it would run, or why it may not start.

def test_the_review_shows_the_command_the_check_answered() -> None:
    got = _review("ingest", "Extract the papers due", {"limit": "5"})
    assert "zotwise ingest" in got["dialog"] and "would run:" not in got["dialog"]


def test_a_start_the_check_refuses_does_not_start_and_says_why() -> None:
    from zotwise.control.jobs import Outcome
    refused = Outcome("refused", "ingest is parked and cannot be started: the PDFs are moving", "ingest").as_dict()
    got = _review("ingest", "Extract the papers due", {"limit": "5"}, plan=refused)
    assert "Not started" in got["dialog"] and "the PDFs are moving" in got["dialog"]
    assert not [c for c in got["starts"] if "--yes" in c]


def test_a_usd_total_above_the_config_cap_is_refused_before_any_check() -> None:
    got = _review("discovery.triage", "judge the due", {"limit": "10", "route": "batch_api", "usd_total": "45"})
    assert "A dollar limit is needed" in got["dialog"] and "per-run cap of $20" in got["dialog"]
    assert not got["starts"]


# Setup's schedules: an agent installed with a time the status cannot read is one to install again, as its line says.

_OPEN_SETUP = """
  document.querySelector('[data-tab="setup"]').click();
  await wait(500);
"""


def test_an_installed_schedule_with_no_readable_time_asks_to_be_installed_again(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    # As the status gives it for a plist whose time cannot be read: installed, no time, no next run, the fix.
    s["schedules"]["value"]["weekly"].update({"installed": True, "installed_when": None, "next": None,
                                              "fix": "scripts/weekly_run.sh --install"})
    dom = render(s, steps=_OPEN_SETUP)
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    sched = text_of(dom, "s-sched")
    assert "next unknown (install it again)" in sched
    weekly = re.search(r'<div class="group"><h3><span class="dot (\w+)"></span>Scheduled ingest</h3>(.*?)</div></div>',
                       dom, re.S)
    assert weekly is not None and weekly.group(1) == "warn"
    assert 'class="btn sm primary"' in weekly.group(2) and "Install again" in weekly.group(2)
    # The fixture's own weekly agent, installed at the time config gives, stays green with a plain Install.
    plain = re.search(r'<div class="group"><h3><span class="dot (\w+)"></span>Scheduled ingest</h3>(.*?)</div></div>',
                      render(snap, steps=_OPEN_SETUP), re.S)
    assert plain is not None and plain.group(1) == "ok" and "Install again" not in plain.group(2)


def test_the_version_line_follows_each_refresh_while_settings_is_open(snap: Dict[str, Any], tmp_path: Path) -> None:
    # Opened before (or left open across) a change, Settings' last line is drawn again with each status read.
    old, now = "1111111" + "a" * 33, "2222222" + "b" * 33
    later = _version_status(snap, now, now)
    steps = _OPEN_SETTINGS + f"""
  window.__fixtures.status = {json.dumps(later)};
  // What the 30-second timer does: the window shown again reads the status at once.
  document.dispatchEvent(new Event("visibilitychange"));
  await wait(400);
"""
    dom = render(_version_status(snap, old, old), steps=steps, page=_stamped(tmp_path, old))
    got = calls(dom)
    assert "stepError" not in got, got.get("stepError")
    assert text_of(dom, "version-line") == "App 2026-12-16 (1111111) · zotwise 2222222"


def test_the_review_shows_the_dry_run_twins_own_output() -> None:
    # The twin runs as `control start <twin> --yes --foreground --json`, answered as production answers a read
    # action run in the foreground: its output is what the review's dry-run box shows.
    from zotwise.control.jobs import Outcome
    ran = Outcome("ran", "weekly_run.dry_run exited 0", "weekly_run.dry_run", ["scripts/weekly_run.sh", "--dry-run"],
                  code=0, stdout="Dry run: the weekly run would ingest 3 papers").as_dict()
    got = _review("weekly_run.now", "scheduled ingest", {}, extra='form.querySelector("[data-allow-batch]").checked = true;',
                  foreground=ran)
    assert "Dry run: the weekly run would ingest 3 papers" in got["dialog"], got["dialog"]



# Every holder a weekly step writes into the library lock, as that step's code writes it: while one of them holds
# the lock, a young block with no pid is the running weekly run.
_WEEKLY_STEP_HOLDERS = ["pid 4242 discovery add-ticked 20261208T183005Z", "pid 4242 ingest run 20261208T183005Z",
                        "pid 4242 consolidate 20261208T183005Z", "pid 4242 summaries 20261208T183005Z",
                        "pid 4242 equations fill 20261208T183005Z", "pid 4242 check", "pid 4242 all (render)"]


@pytest.mark.parametrize("holder", _WEEKLY_STEP_HOLDERS)
def test_a_young_block_with_no_pid_is_running_while_any_weekly_step_holds_the_lock(snap: Dict[str, Any],
                                                                                   holder: str) -> None:
    s = _idle(snap)
    # A zotwise from before the block's state was given: the lock and the age decide.
    s["last_runs"]["value"]["weekly"].update({"started": _local(2), "ended": None, "outcome": None, "note": None,
                                              "state": None})
    s["last_runs"]["value"]["waiting"] = []
    s["locks"]["value"]["library"] = {"holder": holder, "since": "2026-12-08T18:30-05:00"}
    assert "Scheduled ingest" in text_of(render(s), "now")


# ---------- History dots follow each run's result ----------

def _dots(dom: str) -> Dict[str, Dict[str, str]]:
    """Each History row's dot, by the row's title: its class and its hover text."""
    runs = dom[dom.index('id="h-runs"'):]
    got = {}
    for m in re.finditer(r'<span class="dot ?([a-z]*)"(?: data-tip="([^"]*)")?></span><span[^>]*><b>([^<]+)</b>', runs):
        got.setdefault(m.group(3), {"cls": m.group(1), "tip": m.group(2) or ""})
    return got


def _job(job_id: str, action: str, result: Optional[str], why: str, started: str) -> Dict[str, Any]:
    job = {"id": job_id, "action": action, "params": {}, "argv": ["uv", "run", "zotwise", action], "caller": "app",
           "pid": 4300, "pgid": 4300, "started": started, "allow_batch": False, "log": f"/home/example/{job_id}.log",
           "state": "running" if result == "running" else "ended", "exit_code": None, "ended": None}
    if result is not None:
        job.update(result=result, result_why=why)
    return job


def test_history_dots_follow_each_runs_result_with_its_why_on_hover(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["last_runs"]["value"]["weekly"].update(result="error", result_why="consolidate: zotwise consolidate exited 1")
    jobs = [_job("20261208T100000Z-db", "db.build", "running", "running", "2026-12-08T10:00:00+00:00"),
            _job("20261207T100000Z-summaries", "summaries", "stopped", "usage cap (exit 3)", "2026-12-07T10:00:00+00:00"),
            _job("20261205T100000Z-check", "check", None, "", "2026-12-05T10:00:00+00:00")]
    dots = _dots(render(status=s, jobs=jobs))
    assert dots["Scheduled ingest"] == {"cls": "fail", "tip": "consolidate: zotwise consolidate exited 1"}
    assert dots["Scheduled discovery"] == {"cls": "warn", "tip": "triage: 5-hour usage cap"}
    assert dots["Rebuilding the database"] == {"cls": "run", "tip": "running"}
    assert dots["Concept summaries written"] == {"cls": "warn", "tip": "usage cap (exit 3)"}
    # A job from an older zotwise, with no result: a plain dot, no guess from its words.
    assert dots["Extractions checked"] == {"cls": "", "tip": ""}


def test_a_batched_run_that_found_nothing_is_green_though_its_words_say_failing(dom: str) -> None:
    dots = _dots(dom)
    assert dots["Batched run · ingest"] == {"cls": "ok", "tip": "nothing extracted"}
    # The outcome line is the log's own words, as before.
    assert "only held or failing papers left" in text_of(dom, "h-runs")
    assert dots["Scheduled ingest"] == {"cls": "ok", "tip": "completed"}


# ---------- the usage card: bars like Claude's own usage page ----------

# 10:00 on a Thursday; the 5-hour window started 3 h 33 min ago, the weekly one a day and 5 h ago.
NOW = datetime.fromisoformat("2026-12-17T10:00:00-05:00")


def _usage(snap: Dict[str, Any], five: Optional[float] = 52.0, week: Optional[float] = 30.0, age: float = 0.2,
           five_resets: Optional[str] = "2026-12-17T11:27:00-05:00",
           week_resets: Optional[str] = "2026-12-23T05:00:00-05:00", state: str = "current") -> Dict[str, Any]:
    s = copy.deepcopy(snap)
    u = s["usage"]["value"]
    u["state"] = state
    u["from_log"]["age_hours"] = age
    u["five_hour"] = {"pct": five, "resets": five_resets, "reset_since_reading": False}
    u["weekly"] = {"pct": week, "resets": week_resets, "reset_since_reading": False}
    u["over"] = {k: [] for k in u["over"]}
    return s


def _bar(dom: str, window: str) -> str:
    """The HTML of one window's bar, up to the next window's or the note."""
    start = dom.index(f'id="usage-{window}"')
    ends = [i for i in (dom.find('id="usage-', start + 10), dom.find('class="small muted usage-note"', start)) if i > 0]
    return dom[start:min(ends)]


def test_a_current_reading_shows_bars_with_cap_ticks_and_where_now_is(snap: Dict[str, Any]) -> None:
    dom = render(status=_usage(snap), now=NOW)
    five, week = text_of(dom, "usage-five_hour"), text_of(dom, "usage-weekly")
    assert five.startswith("Current session (5 hours) Resets") and week.startswith("This week Resets")
    assert "52% · read 12 min ago" in five and "30% · read 12 min ago" in week
    assert "Now: 3 hr 33 min of 5 hr" in five and "Now: day 2 of 7" in week
    # The fill is the accent below 80% of the cap; the tick sits at the weekly run's cap for that window.
    assert "fill-acc" in _bar(dom, "five_hour") and "fill-acc" in _bar(dom, "weekly")
    assert 'class="utick"style="left:90%' in _bar(dom, "five_hour").replace(" ", "")
    assert 'class="utick"style="left:60%' in _bar(dom, "weekly").replace(" ", "")
    # A fresh reading's age is grey, with no word about Claude's own page.
    assert "age-old" not in _bar(dom, "five_hour") and "Claude's own usage page" not in tips(dom)
    assert "read 12 min ago" in text_of(dom, "usage-sum")
    assert "The tick on each bar" in text_of(dom, "p-usage") and "ring" not in text_of(dom, "p-usage")


def test_a_reading_14_hours_old_says_so_in_amber_and_points_at_claudes_own_page(snap: Dict[str, Any]) -> None:
    dom = render(status=_usage(snap, age=14.0), now=NOW)
    assert "52% · read 14 h ago" in text_of(dom, "usage-five_hour")
    assert "age-old" in _bar(dom, "five_hour")
    assert "Claude's own usage page" in tips(dom)


def test_a_window_past_its_reset_reads_new_window_with_no_marker(snap: Dict[str, Any]) -> None:
    # The 5-hour reset was at 9:00, an hour before now; the snapshot has not caught up.
    dom = render(status=_usage(snap, five_resets="2026-12-17T09:00:00-05:00"), now=NOW)
    five = text_of(dom, "usage-five_hour")
    assert "new window" in five and "52%" not in five and "Now:" not in five
    assert "unow" not in _bar(dom, "five_hour") and "fill-idle" in _bar(dom, "five_hour")
    # The snapshot's own word that the window reset since the reading counts the same.
    s = _usage(snap)
    s["usage"]["value"]["weekly"]["reset_since_reading"] = True
    week = text_of(render(status=s, now=NOW), "usage-weekly")
    assert "new window" in week and "Now:" not in week


def test_no_reading_leaves_the_bars_grey(snap: Dict[str, Any]) -> None:
    s = _usage(snap, five=None, week=None, five_resets=None, week_resets=None, state="none")
    dom = render(status=s, now=NOW)
    for window in ("five_hour", "weekly"):
        assert "fill-idle" in _bar(dom, window) and "unow" not in _bar(dom, window)
        assert "no reading" in text_of(dom, f"usage-{window}")
    assert "0%" not in text_of(dom, "p-usage")


def test_a_reading_at_or_over_the_cap_fills_red_and_near_it_amber(snap: Dict[str, Any]) -> None:
    dom = render(status=_usage(snap, five=95.0, week=50.0), now=NOW)
    # 95 is over the 5-hour cap of 90; 50 is past 80% of the weekly cap of 60.
    assert "fill-bad" in _bar(dom, "five_hour") and "fill-warn" in _bar(dom, "weekly")


# ---------- the corpus card's colours and More blocks ----------

def _num(dom: str, element_id: str, value: str) -> str:
    """The class of the number shown as `value` inside one element."""
    part = dom[dom.index(f'id="{element_id}"'):]
    m = re.search(rf'<b(?: class="([^"]*)")?>{re.escape(value)}</b>', part)
    assert m, (element_id, value)
    return m.group(1) or ""


def test_ticked_lines_a_run_left_show_only_when_there_are_some(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    for left, words in ((2, "2 ticked lines left"), (1, "1 ticked line left"), (0, None), (None, None)):
        s["discovery"]["value"]["ticked_left"] = left
        text = " ".join(text_of(render(status=s), "p-corpus").split())
        assert (words in text) if words else ("ticked line" not in text), left
    del s["discovery"]["value"]["ticked_left"]          # an older zotwise
    assert "ticked line" not in text_of(render(status=s), "p-corpus")


def test_corpus_numbers_are_coloured_by_kind_and_zero_is_plain(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["concepts"] = {"ok": True, "value": {"summaries_due": 12, "summaries_refused": 0, "equations_due": 0,
                                           "null_equations": 0, "equations_stored": 30,
                                           "equations_no_page_or_pdf": 0, "merges_pending": 4}}
    s["discovery"]["value"]["ticked_added"] = 0
    dom = render(status=s)
    assert _num(dom, "corpus-library", "412") == "n-done"
    assert _num(dom, "corpus-library", "28") == "n-queued"
    assert _num(dom, "corpus-library", "3") == "n-needs"
    assert _num(dom, "corpus-next", "12") == "n-queued"
    assert _num(dom, "corpus-next", "0") == "n-zero"
    assert _num(dom, "corpus-next", "4") == "n-needs"
    assert _num(dom, "corpus-discovery", "3,668") == "n-queued"
    assert _num(dom, "corpus-discovery", "0") == "n-zero"
    assert _num(dom, "more-map", "4") == "n-needs"
    assert "uses your usage" not in text_of(dom, "p-corpus")


def test_corpus_more_is_three_blocks_and_an_empty_one_is_left_out(dom: str, snap: Dict[str, Any]) -> None:
    assert text_of(dom, "more-map").startswith("Concept map")
    assert text_of(dom, "more-extraction").startswith("Extraction")
    assert "refused, not extracted" in text_of(dom, "more-extraction")
    store = text_of(dom, "more-store")
    assert store.startswith("Discovery store") and "Store 24,310" in store and "Reference papers" in store
    s = copy.deepcopy(snap)
    s["map"]["value"].update(exists=False, proposal=False)
    plain = render(status=s)
    assert 'id="more-map"' not in plain and 'id="more-extraction"' in plain


# ---------- information counts in teal, More's colours, the one-line footer ----------

class _Numbers(HTMLParser):
    """Every number (a <b>) inside the element with one id: its class and its text."""

    def __init__(self, wanted: str) -> None:
        super().__init__()
        self.wanted, self.depth, self.open = wanted, 0, None   # type: ignore[var-annotated]
        self.got: List[Tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        a = dict(attrs)
        if tag in _ById.VOID:
            return
        if self.depth:
            self.depth += 1
            if tag == "b":
                self.open = [a.get("class") or "", ""]
        elif a.get("id") == self.wanted:
            self.depth = 1

    def handle_endtag(self, tag: str) -> None:
        if not self.depth or tag in _ById.VOID:
            return
        self.depth -= 1
        if tag == "b" and self.open is not None:
            self.got.append((self.open[1].strip(), self.open[0]))
            self.open = None

    def handle_data(self, data: str) -> None:
        if self.open is not None:
            self.open[1] += data


def _numbers(dom: str, element_id: str) -> List[Tuple[str, str]]:
    p = _Numbers(element_id)
    p.feed(dom)
    return p.got


def test_every_more_number_has_its_colour(snap: Dict[str, Any]) -> None:
    dom = render(status=snap)
    # Information counts teal; done things green; things that need a decision amber.
    assert _numbers(dom, "more-map") == [("24", "n-info"), ("878", "n-done"), ("3", "n-done"), ("4", "n-needs"),
                                         ("1", "n-needs")]
    assert _numbers(dom, "more-extraction") == [("1", "n-needs"), ("6", "n-done"), ("4", "n-needs")]
    assert _numbers(dom, "more-store") == [("24,310", "n-info"), ("184", "n-info"), ("212", "n-info")]


def test_every_more_number_at_zero_is_plain(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["map"]["value"].update(groups=0, hubs_placed=0, by_meaning=0, unplaced=0, proposal=False)
    s["corpus"]["value"]["papers"].update(refused_waiting=0, refused_then_extracted=0,
                                          refused_then_extracted_elsewhere=0)
    s["discovery"]["value"].update(reference_papers=0, no_identifier=0)
    s["discovery"]["value"]["store"]["total"] = 0
    dom = render(status=s)
    for block, n in (("more-map", 4), ("more-extraction", 3), ("more-store", 3)):
        got = _numbers(dom, block)
        assert len(got) == n and all(cls == "n-zero" for _, cls in got), (block, got)


def test_the_info_colour_reads_in_both_themes() -> None:
    """--info is set in the light theme and in both dark blocks, and as text on the card it passes WCAG AA (4.5:1)."""
    css = (Path(__file__).resolve().parents[1] / "app" / "zotwise.html").read_text(encoding="utf-8")
    css = css[css.index("<style>"):css.index("</style>")]

    def lum(hex_: str) -> float:
        if len(hex_) == 4:      # #fff
            hex_ = "#" + "".join(ch * 2 for ch in hex_[1:])
        c = [int(hex_[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]

    def ratio(a: str, b: str) -> float:
        hi, lo = sorted((lum(a), lum(b)), reverse=True)
        return (hi + 0.05) / (lo + 0.05)

    blocks = [css[css.index(":root{"):], css[css.index("@media (prefers-color-scheme:dark)"):],
              css[css.index(":root[data-theme=dark]{"):]]
    for block in blocks:
        block = block[:block.index("}")]
        info = re.search(r"--info:(#[0-9a-f]{6})", block)
        panel = re.search(r"--panel:(#[0-9a-f]{6}|#[0-9a-f]{3})\b", block)
        assert info and panel, block[:60]
        assert ratio(info.group(1), panel.group(1)) >= 4.5, (info.group(1), panel.group(1))
    assert "b.n-info{color:var(--info)}" in css


FOOT_NOW = datetime.fromisoformat("2026-12-17T10:00:00-05:00")


def _foot_parts(dom: str) -> List[Tuple[str, str, str]]:
    """The footer's parts in order: label, value and the value's class."""
    foot = dom[dom.index('id="corpus-foot"'):]
    foot = foot[:foot.index("</div>")]
    return [(m.group(1).strip(), html.unescape(m.group(3)), m.group(2))
            for m in re.finditer(r'<span class="flab">([^<]*)</span>\s*<span class="([^"]*)">([^<]*)</span>', foot)]


def test_the_footer_is_one_line_in_order_with_ages_over_a_day_in_amber(snap: Dict[str, Any]) -> None:
    dom = render(status=snap, now=FOOT_NOW)
    # The fixture's database and render are from Dec 1, over two weeks old; the Zotero snapshot is 20 h old.
    assert text_of(dom, "corpus-foot") == "Built 16 days ago · Rendered 16 days ago · Zotero read 20 h ago"
    assert _foot_parts(dom) == [("Built", "16 days ago", "t age-old"), ("Rendered", "16 days ago", "t age-old"),
                                ("Zotero read", "20 h ago", "t")]
    s = copy.deepcopy(snap)
    s["corpus"]["value"]["database"]["built"] = "2026-12-16T22:00:00-05:00"
    s["corpus"]["value"]["render"]["last"] = "2026-12-16T09:00:00-05:00"
    s["corpus"]["value"]["papers"]["inventory_age_hours"] = 30.0
    parts = _foot_parts(render(status=s, now=FOOT_NOW))
    # 12 h is fresh, 25 h is past a day, and a 30 h old snapshot is too.
    assert parts == [("Built", "12 h ago", "t"), ("Rendered", "25 h ago", "t age-old"),
                     ("Zotero read", "30 h ago", "t age-old")]


FOOT_STYLE = r"""
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(120);
  const css = (e) => getComputedStyle(e);
  const part = document.querySelector("#corpus-foot .fpart");
  const lab = css(part.querySelector(".flab")), val = css(part.querySelector(".t"));
  window.__calls.foot = {body: css(document.body).fontFamily, labFont: lab.fontFamily, valFont: val.fontFamily,
    labStyle: lab.fontStyle, valStyle: val.fontStyle, labColor: lab.color, valColor: val.color};
"""


def test_the_footer_values_are_upright_in_the_ui_font_and_darker_than_the_italic_labels(snap: Dict[str, Any]) -> None:
    got = calls(render(status=snap, steps=FOOT_STYLE))
    assert "stepError" not in got, got.get("stepError")
    foot = got["foot"]
    # The values read as the labels' own words, not as code: the page's UI font, not the mono one.
    assert foot["valFont"] == foot["labFont"] == foot["body"] and "monospace" not in foot["valFont"], foot
    assert (foot["labStyle"], foot["valStyle"]) == ("italic", "normal"), foot
    assert foot["valColor"] != foot["labColor"], foot


# ---------- History: a control job's words follow its result ----------

def test_a_jobs_outcome_words_follow_its_result(snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    jobs = []
    for day, (action, code, result) in enumerate((("summaries", 3, "stopped"), ("equations.fill", 5, "stopped"),
                                                   ("db.build", 1, "error"), ("check", 0, "finished"))):
        job = _job(f"2026121{day}T100000Z-{action}", action, result, f"exit {code}", f"2026-12-1{day}T10:00:00+00:00")
        job.update(exit_code=code, ended=f"2026-12-1{day}T10:05:00+00:00")
        jobs.append(job)
    runs = text_of(render(status=s, jobs=jobs), "h-runs")
    assert "stopped at a usage cap" in runs and "stopped: another run holds the lock" in runs
    assert "failed, exit 1" in runs and "completed" in runs
    assert "failed, exit 3" not in runs and "failed, exit 5" not in runs


# ---------- a narrow window ----------

NARROW = r"""
  const out = {};
  for (const tab of ["dashboard", "history", "control", "setup", "help", "settings"]) {
    document.querySelector(`[data-tab="${tab}"]`)?.click();
    await wait(120);
    out[tab] = [document.documentElement.scrollWidth, document.documentElement.clientWidth];
    // A run's words keep the row's width; its buttons go below them.
    if (tab === "history") {
      out.runText = document.querySelector("#h-runs .runrows>div>:nth-child(2)").getBoundingClientRect().width;
      // Open, the fold and its groups fit too.
      document.querySelector("#h-more").click();
      await wait(120);
      out.historyOpen = [document.documentElement.scrollWidth, document.documentElement.clientWidth];
      out.groupText = document.querySelector("#h-more-body .runrows>div>:nth-child(2)").getBoundingClientRect().width;
    }
  }
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(120);
  // Each footer part on one line: the footer wraps between parts, never inside one.
  // Lines are counted by distinct tops: an inline part can give several rects on one line (one per fragment,
  // which depends on the platform's fonts).
  out.footParts = [...document.querySelectorAll("#corpus-foot .fpart")].map((e) => {
    const tops = [...e.getClientRects()].filter((r) => r.width > 0).map((r) => r.top).sort((a, b) => a - b);
    return tops.filter((t, i) => i === 0 || t - tops[i - 1] > 8).length;
  });
  // Nothing on the corpus card reaches past the card's own edge (a page can fit and a card still spill).
  const card = document.querySelector("#p-corpus");
  out.spills = card.scrollWidth - card.clientWidth;
  window.__calls.narrow = out;
"""


def test_at_420_px_no_page_scrolls_sideways_and_the_footer_wraps_between_parts(snap: Dict[str, Any]) -> None:
    got = calls(render(status=snap, steps=NARROW, width=420))
    assert "stepError" not in got, got.get("stepError")
    narrow = got["narrow"]
    for tab in ("dashboard", "history", "control", "setup", "help", "settings"):
        scroll, client = narrow[tab]
        # 420 less a vertical scrollbar where the platform draws one (15 px on Linux, none on macOS); a client
        # this narrow also shows the frame did not fall back to Chrome's 500 px window minimum.
        assert 400 <= client <= 420 and scroll <= client, (tab, scroll, client)
    assert narrow["runText"] >= 200, narrow["runText"]
    assert narrow["historyOpen"][0] <= narrow["historyOpen"][1] and narrow["groupText"] >= 200, narrow
    assert narrow["footParts"] == [1, 1, 1]
    assert narrow["spills"] <= 0


# ---------- partial runs: some feeds failed, the rest finished ----------

def test_a_partial_discovery_run_is_green_with_its_failed_feeds_in_amber(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["last_runs"]["value"]["sunday"].update(result="finished", result_why="Europe PMC failed; asked again next run",
                                             feeds_partial=["europepmc"])
    dom = render(s)
    assert _dots(dom)["Scheduled discovery"] == {"cls": "ok", "tip": "Europe PMC failed; asked again next run"}
    assert re.search(r'<div class="small warn run-warn">Europe PMC failed; asked again next run</div>', dom)
    # A run with no failed feed has no amber line.
    assert 'class="small warn run-warn"' not in render(snap)


def test_the_last_night_line_says_partial_in_amber_not_failed(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    line = "Stored 13774 candidates from this run; nothing triaged, no note written (collect only). " \
           "Feeds: partial (europepmc failed)"
    s["schedules"]["value"]["collect"]["last"] = {
        "last": "2026-12-17T07:50:55+00:00", "code": 0, "failures": 0, "partial": ["europepmc"], "result": line,
        "state": "finished", "result_why": "Europe PMC failed; asked again next run"}
    s["discovery"]["value"]["collected_through"] = {
        "journal": {"name": "Journals", "day": "2026-12-17", "behind_days": 0, "late": False},
        "europepmc": {"name": "Europe PMC", "day": "2026-12-08", "behind_days": 9, "late": True}}
    dom = render(s, steps=_OPEN_SETUP)
    assert "stepError" not in calls(dom)
    night = text_of(dom, "night-last")
    assert "partial (Europe PMC failed; asked again next run)" in night and "failed (exit" not in night
    assert re.search(r'<p id="night-last" class="small warn"', dom)
    assert text_of(dom, "night-through") == "Collected through: Journals 2026-12-17 · Europe PMC 2026-12-08"
    assert '<span class="warn">Europe PMC 2026-12-08</span>' in dom
    assert '<span class="">Journals 2026-12-17</span>' in dom


# ---------- History: the scheduled runs on top, then one group per kind ----------

def _next_words(iso: str) -> str:
    """The next-run words the page writes, in this machine's time zone (the browser's)."""
    at = datetime.fromisoformat(iso).astimezone()
    return f"next {at:%a} {at.strftime('%I:%M %p').lstrip('0').lower()}"


def test_history_names_the_scheduled_runs_with_their_next_start(dom: str, snap: Dict[str, Any]) -> None:
    runs = text_of(dom, "h-runs")
    top = runs[:runs.index("Batched runs")]
    for name in ("Scheduled ingest", "Scheduled discovery", "Nightly discovery collect"):
        assert name in top, top
    for old in ("Weekly run", "Discovery run", "Auto run"):
        assert old not in runs, old
    sched = snap["schedules"]["value"]
    assert _next_words(sched["weekly"]["next"]) in top and _next_words(sched["collect"]["next"]) in top
    # The discovery schedule is not installed in the fixture: amber words, no next run.
    assert re.search(r'<b>Scheduled discovery</b><span class="small warn run-next"> not installed</span>', dom)


def test_history_groups_come_in_order_with_the_latest_shown_and_the_rest_folded(dom: str) -> None:
    runs = dom[dom.index('id="h-runs"'):dom.index('id="h-merges"')]
    titles = re.findall(r'<h3 class="small muted run-group-title">([^<]+)</h3>', runs)
    assert titles == ["Batched runs", "Consolidate", "Summaries and equations", "Triage", "Checks and map", "Other"]
    groups = re.findall(r'<div class="run-group" data-kind="(\w+)">(.*?)(?=<div class="run-group"|$)', runs, re.S)
    for kind, body in groups:
        rows = re.findall(r'<div( hidden="")?><span class="dot', body)
        # The latest run shows; every older one waits behind the group's own Show all.
        assert rows[0] == "" and all(r for r in rows[1:]), (kind, rows)
        if len(rows) > 1:
            assert f"Show all {len(rows)}" in body, kind
    # A run a runner started says which.
    assert "in Batched run · summaries" in text_of(dom, "h-runs") and "in Scheduled ingest" in text_of(dom, "h-runs")


def test_an_opened_group_stays_open(snap: Dict[str, Any]) -> None:
    steps = """
  const more = [...document.querySelectorAll('#h-runs .run-group[data-kind="summaries"] .more .btn')][0];
  more.click();
  await wait(100);
  // Away and back: History is drawn again from scratch.
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(150);
  document.querySelector('[data-tab="history"]').click();
  await wait(300);
  window.__calls.more = document.querySelector('#h-runs .run-group[data-kind="summaries"] .more .btn').textContent;
"""
    got = calls(render(steps=steps))
    assert "stepError" not in got, got.get("stepError")
    assert got["more"] == "Show fewer"
    # Read back from the settings, the group opens again on the next start.
    dom = render(settings={"folds": {"h-runs-summaries": False}})
    body = dom[dom.index('data-kind="summaries"'):]
    body = body[:body.index('<div class="run-group"')]
    assert "Show fewer" in body and 'hidden=""' not in body


def test_a_consolidate_run_with_merges_left_has_revert_and_a_reverted_one_says_so(dom: str) -> None:
    body = dom[dom.index('data-kind="consolidate"'):]
    body = body[:body.index('<div class="run-group"')]
    assert body.count(">Revert</button>") == 1 and "btn sm danger" in body
    assert ">reverted</span>" in body
    steps = """
  [...document.querySelectorAll('#h-runs button')].find((b) => b.textContent === "Revert").click();
  await wait(300);
  window.__calls.dialog = document.querySelector("#dlg-in")?.textContent || "";
"""
    got = calls(render(steps=steps))
    assert "Revert this consolidate run" in got["dialog"], got["dialog"]


def test_the_consolidate_and_regroup_panels_are_gone(dom: str) -> None:
    assert 'id="h-consolidate"' not in dom and 'id="h-regroup"' not in dom
    history = text_of(dom, "view-history")
    assert "Consolidate runs" not in history and "Regroup proposal" not in history
    # A waiting proposal still counts on the corpus card.
    s = json.loads((FIXTURES / "status.json").read_text(encoding="utf-8"))
    s["map"]["value"]["proposal"] = True
    assert "regroup proposal waiting" in text_of(render(s), "p-corpus")


_OLD_NAMES = ("Weekly run", "weekly run", "Discovery run", "discovery run", "Auto run", "auto run", "Nightly collect",
              "nightly collect")


def _old_names(page: str) -> List[str]:
    """The old run names in a rendered page's text and hover tips. The weekly note's file name
    (`Weekly run YYYY-MM-DD.md`) keeps its name, so a path to it is not counted."""
    words = re.sub(r"<[^>]+>", " ", re.sub(r"<(script|style)\b.*?</\1>", "", page, flags=re.S)) + " " + " ".join(tips(page))
    words = re.sub(r"Weekly run \d{4}-\d\d-\d\d\.md", "", html.unescape(words))
    return [old for old in _OLD_NAMES if old in words]


def test_the_history_names_hold_across_the_app(snap: Dict[str, Any]) -> None:
    # The dashboard's Now strip and every view, then Setup's schedules, with a scheduled ingest running and the
    # discovery agent installed so its group shows its own words.
    s = copy.deepcopy(snap)
    s["schedules"]["value"]["sunday"]["installed"] = True
    assert _old_names(render(s)) == []
    setup = render(s, steps=_OPEN_SETUP)
    sched = text_of(setup, "s-sched")
    for name in ("Scheduled ingest", "Scheduled discovery", "Nightly discovery collect", "Follow Scheduled ingest"):
        assert name in sched, name
    assert _old_names(setup) == []


def test_a_batched_job_is_named_for_its_command(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    s["jobs"] = {"ok": True, "value": [{"id": "20261218T120000Z-ab12", "action": "auto_run.ingest", "state": "running",
                                        "started": "2026-12-18T12:00:00+00:00", "params": {}}]}
    now = text_of(render(s), "now")
    assert "Batched run \u00b7 ingest" in now, now


# ---------- History: one More runs fold; the Now strip's Last line ----------

def test_more_runs_is_one_closed_fold_holding_the_groups_in_order(dom: str) -> None:
    head = re.search(r'<button id="h-more" class="fold more-runs" type="button" aria-expanded="(\w+)">([^<]*)</button>',
                     dom)
    # The header is the words alone: no count, no newest run.
    assert head is not None and head.groups() == ("false", "More runs")
    body = dom[dom.index('<div id="h-more-body"'):dom.index('id="h-merges"')]
    assert body.startswith('<div id="h-more-body" hidden="">')
    titles = re.findall(r'<h3 class="small muted run-group-title">([^<]+)</h3>', body)
    assert titles == ["Batched runs", "Consolidate", "Summaries and equations", "Triage", "Checks and map", "Other"]
    # The scheduled rows stay on top, outside the fold, and the merges to review are their own panel below it.
    runs = dom[dom.index('id="h-runs"'):dom.index('<div id="h-more-body"')]
    assert "Scheduled ingest" in runs and "Nightly discovery collect" in runs
    assert dom.index('id="h-merges"') > dom.index('<div id="h-more-body"')


def test_more_runs_stays_open_once_opened(snap: Dict[str, Any]) -> None:
    steps = """
  document.querySelector("#h-more").click();
  await wait(100);
  const shown = !document.querySelector("#h-more-body").hidden;
  // Show all still works inside the fold.
  document.querySelector('#h-runs .run-group[data-kind="summaries"] .more .btn').click();
  await wait(100);
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(150);
  document.querySelector('[data-tab="history"]').click();
  await wait(300);
  window.__calls.fold = { shown, after: !document.querySelector("#h-more-body").hidden,
    expanded: document.querySelector("#h-more").getAttribute("aria-expanded"),
    more: document.querySelector('#h-runs .run-group[data-kind="summaries"] .more .btn').textContent };
"""
    got = calls(render(steps=steps))
    assert "stepError" not in got, got.get("stepError")
    assert got["fold"] == {"shown": True, "after": True, "expanded": "true", "more": "Show fewer"}
    # Kept in the settings: open on the next start too.
    dom = render(settings={"folds": {"h-runs-more": False}})
    assert '<div id="h-more-body">' in dom


def test_no_run_in_any_group_means_no_fold(snap: Dict[str, Any]) -> None:
    s = copy.deepcopy(snap)
    for g in s["runs_history"]["value"]["groups"]:
        g["rows"], g["count"] = [], 0
    s["jobs"]["value"] = []
    dom = render(s)
    assert 'id="h-more"' not in dom and "Scheduled ingest" in text_of(dom, "h-runs")


def _last_line(s: Dict[str, Any]) -> Tuple[str, str]:
    dom = render(s)
    m = re.search(r'<button id="now-last" class="last small"[^>]*?(?: data-tip="([^"]*)")?[^>]*>(.*?)</button>', dom)
    assert m is not None, text_of(dom, "now")
    return re.sub(r"<[^>]+>", "", m.group(2)), m.group(0)


def test_the_last_line_names_the_last_lock_taking_run(snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    text, tag = _last_line(s)
    # A typed consolidate: its own name, how long ago it ended, ok in the strip's grey; its outcome on hover.
    assert re.fullmatch(r"Last: Consolidate \d+ (?:days|h|min) ago, ok", text), text
    assert "38 applied, 120 to review" in html.unescape(tag) and '<span class="warn">' not in tag
    # A step of a scheduled run is named for the run, the step on hover.
    s["runs_history"]["value"]["last"].update(name="Scheduled ingest", command="consolidate 20261204T151500Z")
    text, tag = _last_line(s)
    assert text.startswith("Last: Scheduled ingest ") and "consolidate 20261204T151500Z" in tag
    # Stopped in amber, failed in red, the why on hover.
    s["runs_history"]["value"]["last"].update(result="stopped", result_why="stopped at a usage cap")
    text, tag = _last_line(s)
    assert text.endswith(", stopped") and '<span class="warn">stopped</span>' in tag and "usage cap" in tag
    s["runs_history"]["value"]["last"].update(result="error", result_why="exit 1")
    assert '<span class="fail">failed</span>' in _last_line(s)[1]
    # No run in the lock history: nothing on the right.
    s["runs_history"]["value"]["last"] = None
    dom = render(s)
    assert 'id="now-last"' not in dom and "Last:" not in text_of(dom, "now")


def test_the_last_line_opens_history(snap: Dict[str, Any]) -> None:
    steps = """
  document.querySelector('[data-tab="dashboard"]').click();
  await wait(100);
  document.querySelector("#now-last").click();
  await wait(150);
  window.__calls.tab = document.querySelector("#view-history").hidden ? "other" : "history";
"""
    got = calls(render(_idle(snap), steps=steps))
    assert "stepError" not in got, got.get("stepError")
    assert got["tab"] == "history"


def test_a_lock_held_by_a_typed_command_is_named_in_plain_words(snap: Dict[str, Any]) -> None:
    s = _idle(snap)
    s["locks"]["value"]["library"] = {"holder": "pid 5150 consolidate 20261218T120000Z", "since": "2026-12-18T07:00-05:00"}
    dom = render(s)
    now = text_of(dom, "now")
    assert "Merging concepts" in now and "lock held" not in now
    assert "consolidate 20261218T120000Z), running" in tips(dom) and "started in a terminal" in tips(dom)


# ---------- papers one model refused and another extracted ----------

CURRENT, BEFORE, OLDER = "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5"


def _refused(key: str, on: Dict[str, int], extracted_with: Optional[str]) -> List[Dict[str, Any]]:
    """The refusal record's rows for one paper, one per model that refused it, as `control status` gives them."""
    return [{"key": key, "model": model, "count": n, "reason": "safety check", "extracted_since": bool(extracted_with),
             "extracted_with": extracted_with, "held_now": False, "title": f"Paper {key}"} for model, n in on.items()]


def _with_refusals(snap: Dict[str, Any], *papers: List[Dict[str, Any]]) -> Dict[str, Any]:
    s = copy.deepcopy(snap)
    s["holds"]["value"] = {"holds": [], "refusals_ever": [row for rows in papers for row in rows]}
    return s


def test_the_fallback_count_is_not_the_whole_library_after_the_main_model_changed(dom: str, snap: Dict[str, Any]) -> None:
    papers = snap["corpus"]["value"]["papers"]
    # The case that matters: most papers on the former main model, which is on the fallback list too.
    assert papers["configured_model"] == CURRENT and BEFORE in papers["refusal_fallback"]
    assert papers["extracted_with_other_model"] > papers["extracted"] / 2
    more = text_of(dom, "more-extraction")
    assert "4 on a fallback model" in more and "407" not in more
    assert "Extracted papers per model: claude-opus-5-5 398 · claude-opus-5 9 · claude-opus-5-6 5" in tips(dom)


def test_an_older_zotwise_without_the_fallback_count_still_shows_its_own(snap: Dict[str, Any]) -> None:
    s = _with_refusals(snap, _refused("AAAA0001", {BEFORE: 3}, OLDER))
    for name in ("extracted_by_model", "refused_then_extracted_elsewhere"):
        del s["corpus"]["value"]["papers"][name]
        s["describe"].pop(f"corpus.papers.{name}")
    dom = render(status=s)
    more = text_of(dom, "more-extraction")
    assert "407 on a model other than claude-opus-5-6" in more and "fallback" not in more
    assert "undefined" not in text_of(dom, "p-corpus") and "Paper AAAA0001" in text_of(dom, "p-holds")


def test_a_paper_asks_only_when_another_model_than_the_one_that_refused_it_extracted_it(snap: Dict[str, Any]) -> None:
    dom = render(status=_with_refusals(
        snap, _refused("AAAA0001", {BEFORE: 1}, BEFORE), _refused("AAAA0002", {BEFORE: 3}, OLDER),
        _refused("AAAA0003", {BEFORE: 2}, CURRENT), _refused("AAAA0004", {CURRENT: 3}, BEFORE),
        _refused("AAAA0005", {BEFORE: 1}, None)))
    holds = text_of(dom, "p-holds")
    for key, asks in (("AAAA0001", False), ("AAAA0002", True), ("AAAA0003", False), ("AAAA0004", True),
                      ("AAAA0005", True)):
        assert (f"Paper {key}" in holds) is asks, key
    # True of both settled papers: one was extracted on the model that refused it, one on the configured model.
    assert "2 more are extracted (at any skill version) and need no decision." in holds


def test_a_paper_two_models_refused_has_one_row_naming_both(snap: Dict[str, Any]) -> None:
    dom = render(status=_with_refusals(snap, _refused("AAAA0001", {BEFORE: 1, CURRENT: 3}, OLDER)))
    assert text_of(dom, "p-holds").count("Paper AAAA0001") == 1
    assert ("AAAA0001: 1 refusal on claude-opus-5-5: safety check; 3 refusals on claude-opus-5-6: safety check"
            in tips(dom))


def test_a_paper_held_on_one_of_the_models_that_refused_it_is_only_in_the_holds_above(snap: Dict[str, Any]) -> None:
    rows = _refused("AAAA0001", {BEFORE: 1, CURRENT: 3}, None)
    rows[1]["held_now"] = True
    s = _with_refusals(snap, rows)
    s["holds"]["value"]["holds"] = [{"key": "AAAA0001", "kind": "refusals", "reason": f"refused on {CURRENT}",
                                     "clear_with": "ingest.refused (with another model)", "title": "Paper AAAA0001"}]
    assert text_of(render(status=s), "p-holds").count("Paper AAAA0001") == 1


def test_a_row_hidden_before_stays_hidden_and_keep_hides_a_paper_with_two_refusals(snap: Dict[str, Any]) -> None:
    s = _with_refusals(snap, _refused("AAAA0001", {BEFORE: 3}, OLDER), _refused("AAAA0002", {BEFORE: 1, CURRENT: 3}, OLDER))
    dom = render(status=s, settings={"kept": [f"AAAA0001@{OLDER}"]})
    holds = text_of(dom, "p-holds")
    assert "Paper AAAA0001" not in holds and "Paper AAAA0002" in holds and "1 kept, so hidden." in holds
    dom = render(status=s, settings={"kept": [f"AAAA0001@{OLDER}"]}, steps="""
  [...document.querySelectorAll('#p-holds .refrows button')].find((b) => b.textContent === 'Keep').click();
  await wait(100);
""")
    assert "stepError" not in calls(dom), calls(dom).get("stepError")
    holds = text_of(dom, "p-holds")
    assert "Paper AAAA" not in holds and "2 kept, so hidden." in holds
