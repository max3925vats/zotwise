"""The app as it renders, not only its source text: the page is loaded in headless Chrome with a recorded status
snapshot (synthetic values in the shape of today's `zotwise control status --json`) and checked for what the
dashboard, History, the menu bar and the notification say. Only the tests that render skip where no Chrome or
Chromium is installed (and fail instead where ZOTWISE_REQUIRE_CHROME is set, as in CI)."""

import copy
import json
import re
from pathlib import Path
from typing import Any, Dict, Optional

import pytest

from app_render import FIXTURES, calls, render, text_of, tips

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
    s["last_runs"]["value"]["waiting"] = []
    dom = render(s)
    # No lock, no job and no wait in its log: the run was stopped.
    assert "Idle." in text_of(dom, "now")
    assert "running or stopped" in text_of(dom, "h-runs")
    # While one of its own steps holds the library lock, the same block is the running weekly run.
    since = "2026-12-08T18:30-05:00"
    s["locks"]["value"]["library"] = {"holder": "pid 4242 ingest run 20261208T183005Z", "since": since}
    assert "Weekly run" in text_of(render(s), "now")
    # Any other holder of the library lock is that holder, not the weekly run.
    s["locks"]["value"]["library"] = {"holder": "pid 4242 ask eval v1", "since": since}
    now = text_of(render(s), "now")
    assert now == "Library lock held"


def test_a_scheduled_run_waiting_for_usage_is_waiting_not_idle(snap: Dict[str, Any]) -> None:
    # The weekly run lets go of its lock while it waits for the 5-hour window: its log's waiting line, carried
    # in the status, is what tells the app it is still going.
    s = _idle(snap)
    s["last_runs"]["value"]["weekly"].update({"ended": None, "outcome": None, "note": None})
    s["last_runs"]["value"]["waiting"] = [{"run": "weekly run", "since": "2026-12-08T19:40-05:00",
                                           "until": "2026-12-08T21:12-05:00",
                                           "message": "5-hour 95% >= 90%, sleeping until 21:12 EST",
                                           "log": "/home/example/zotwise/data/weekly_run.log"}]
    got = render(s)
    now = text_of(got, "now")
    assert "Waiting for usage (weekly run)" in now and "Idle." not in now
    tray = calls(got)["tray"]
    assert tray and tray[-1].startswith("Waiting for usage")
    # The weekly script waiting at its start for another run's library lock: waiting for a lock, not for usage.
    s["last_runs"]["value"]["waiting"] = [{"run": "weekly run", "since": "2026-12-08T18:31-05:00",
                                           "until": "2026-12-08T20:31-05:00", "kind": "lock",
                                           "message": "the library lock is held (pid 4242 ingest)",
                                           "log": "/home/example/zotwise/data/weekly_run.log"}]
    now = text_of(render(s), "now")
    assert "Waiting for a lock (weekly run)" in now and "Idle." not in now and "usage" not in now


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
            config: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    dom = render(steps=_OPEN_TASK % {"name": name, "query": json.dumps(query), "params": json.dumps(params),
                                     "extra": extra}, config=config)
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


def test_settings_edit_a_refusal_model_list_in_order_with_a_free_entry():
    got = _settings("""
  const box = document.querySelector('[data-refusal="consolidate_refusal_models"]');
  set(box.querySelector('select[data-part="model"]'), "claude-opus-5-5");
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
                "consolidate_refusal_models", "triage_refusal_models"):
        assert key in got["text"]
    assert ['consolidate_refusal_models', '["claude-opus-5-5:high","claude-newer-6:low"]', "--apply"] in got["sets"]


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
    status = json.loads(json.dumps(snap))
    status["discovery"]["value"]["explore_runs"] = [{"name": "MM 2026-12-13", "target": "collection:Multimodal", "papers": 40,
                                            "above_bar": 12, "triaged": 10, "read": 3, "to_triage": 2,
                                            "note": None}]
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
    got = _review("weekly_run.now", "weekly run", {}, extra='form.querySelector("[data-allow-batch]").checked = true;')
    dry = [" ".join(c) for c in got["starts"] if "weekly_run.dry_run" in c]
    assert dry and all("--yes" in w and "--foreground" in w for w in dry), got["starts"]
