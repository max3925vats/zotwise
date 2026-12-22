"""The zotwise app's page: it is published as each person's own artifact, so it must carry nothing of one machine
or person (no home path, name or address), and it reaches zotwise only through `control`, `doctor` and `config`
calls, never a command line of its own. Its fixtures are synthetic."""

import json
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app" / "zotwise.html"
FIXTURES = ROOT / "tests" / "fixtures" / "app"
# The settings folders are the one allowed home path; the old name is spelled in pieces, as it is not
# everywhere this file is.
HOME_PATH = re.compile(r'/Users/[A-Za-z]|/home/(?!example\b)[a-z]|~/(?!Library/Application Support/(?:zotwise|lit'
                       r'vault)-app|\.local/bin|")')
EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}")


@pytest.fixture(scope="module")
def html() -> str:
    return APP.read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def script(html: str) -> str:
    return html[html.index('<script type="module">'):]


def test_the_page_names_no_home_path_person_or_address(html: str) -> None:
    assert not HOME_PATH.search(html), HOME_PATH.search(html)
    assert not EMAIL.search(html), EMAIL.search(html)
    names = (ROOT / "public" / "leak_names.txt")
    if names.is_file():
        for line in names.read_text(encoding="utf-8").splitlines():
            term = line.split("#", 1)[0].strip()
            if term:
                assert term.lower() not in html.lower(), term


def test_the_manifest_asks_for_exactly_what_the_page_uses(html: str) -> None:
    tag = re.search(r'<script type="application/json" id="claude-artifacts-manifest">(.*?)</script>', html, re.S)
    assert tag is not None
    assert sorted(json.loads(tag.group(1))["permissions"]) == ["full-access", "menu-bar", "notifications"]


def test_zotwise_is_reached_only_through_control_doctor_and_config(script: str) -> None:
    calls = re.findall(r"\blvJson?\(\[\s*\"([a-z]+)\"", script)
    assert calls and set(calls) <= {"control", "doctor", "config"}, set(calls)
    # The one call outside control, doctor and config: the snapshot check before each refresh, which writes only
    # the Zotero snapshot and only when the library changed, so it is not a task with a job and an action line.
    plain = re.findall(r'\blv(?:Json)?\(\[\s*"([a-z]+)"[^\]]*\]', script)
    assert set(plain) <= {"control", "doctor", "config", "zotero"}, set(plain)
    assert re.findall(r'\blv(?:Json)?\(\[\s*"zotero"[^\]]*\]', script) == ['lv(["zotero", "inventory", "--if-changed"]']
    # The one place a start's words are built, and the only --yes and --allow-batch in the page.
    assert script.count('"--yes"') == 1 and script.count('"--allow-batch"') == 1
    assert re.search(r'const words = \["control", "start", name\]', script)
    # No other zotwise command line spelled out anywhere in the script: those live in the catalogue.
    other = {"ingest", "summaries", "equations", "consolidate", "merges", "discovery", "experiment", "ask", "refs",
             "db", "hubs", "all", "render", "index", "check", "logs", "zotero", "related", "mcp", "migrate"}
    assert not other & set(re.findall(r"zotwise ([a-z]+)", script))
    assert "weekly_run.sh" not in script and "discovery_run.sh" not in script and "auto_run.sh" not in script


def test_other_programs_are_a_fixed_few(script: str) -> None:
    programs = set(re.findall(r'spawnCollect\("([^"]+)"', script))
    assert programs <= {"/bin/zsh", "/usr/bin/open"}, programs


def test_no_em_dashes(html: str) -> None:
    assert "—" not in html and "–" not in html


@pytest.mark.parametrize("name", ["status", "doctor", "config", "log"])
def test_fixtures_are_synthetic(name: str) -> None:
    text = (FIXTURES / f"{name}.json").read_text(encoding="utf-8")
    assert not re.search(r"/Users/|iCloud~md~obsidian|account [0-9a-f]{4}", text)
    assert not EMAIL.search(text.replace("imap.gmail.com", "").replace("imap.mail.me.com", ""))


def test_the_status_fixture_has_every_section_the_app_reads() -> None:
    from zotwise.control.status import SECTIONS
    status = json.loads((FIXTURES / "status.json").read_text(encoding="utf-8"))
    assert set(SECTIONS) | {"schema", "taken", "describe"} == set(status)


def test_the_menu_bar_item_is_off_by_default_and_set_only_when_turned_on(script: str) -> None:
    assert re.search(r"const DEFAULTS = \{[^}]*menuBar: false", script)
    body = script[script.index("async function setTray()"):]
    body = body[:body.index("\n}\n")]
    assert body.index("if (!S.settings.menuBar) return;") < body.index("tray.set(")
    # The menu bar permission is asked for only from the Settings toggle, never at start.
    assert 'request(["full-access", "notifications"])' in script
    assert script.count('request(["menu-bar"])') == 1


def test_every_page_is_reachable_from_the_sidebar_and_the_keyboard(html: str, script: str) -> None:
    tabs = re.findall(r'data-tab="([a-z]+)"', html)
    assert tabs == ["dashboard", "history", "control", "setup", "help", "settings"]
    for n, tab in enumerate(tabs[:5], start=1):
        assert f'"CmdOrCtrl+{n}", click: () => goTab("{tab}")' in script
    # The drag strip is small; the sidebar is the drag region and its buttons are not.
    assert "dragHeight: 28" in script
    assert ".rail>*,.rail button{app-region:no-drag" in html


def test_numbers_never_show_a_placeholder_of_the_old_kind(script: str) -> None:
    assert '"?" :' not in script and "? \"?\"" not in script
    assert 'text: "n/a"' in script


def test_leaving_cleans_up_what_the_page_holds(script: str) -> None:
    body = script[script.index('addEventListener("pagehide"'):]
    body = body[:body.index("\n});")]
    assert "clearTimeout(S.timer)" in body and "pty?.kill()" in body and "tray?.remove()" in body


def test_an_opened_list_and_a_folded_card_survive_a_refresh(script: str) -> None:
    # A background refresh redraws every list; what the person opened or folded is read back, not reset.
    assert "opened: new Set()" in script and "S.opened.has(id)" in script
    assert "folds: {}" in script and "S.settings.folds" in script and "FOLDED = [\"p-usage\"]" in script


def test_keeping_a_refusal_only_hides_it_in_the_app(script: str) -> None:
    # Keep is the app's own setting: it starts nothing and writes nothing in zotwise.
    body = script[script.index("const keep = (r) =>"):]
    body = body[:body.index("\n")]
    assert "S.settings.kept" in body and "saveSettings()" in body
    assert "openTask" not in body and "lvJson" not in body and "runStart" not in body


def test_history_buttons_keep_their_places(script: str) -> None:
    # Open note and Open log are on every run row, greyed out when the run has none, so they never shift.
    row = script[script.index("const runRow = (r) =>"):]
    row = row[:row.index("\n  fill(")]
    assert 'disabled: !r.note' in row and 'disabled: !(r.job || r.log)' in row


def test_merges_come_medium_first_and_can_be_filtered(script: str) -> None:
    assert 'const CONF = ["medium", "low"];' in script
    assert "S.mergeFilter" in script and "rank(a) - rank(b)" in script


def test_an_emptied_merge_filter_falls_back_to_all(script: str) -> None:
    # Accepting the last low merge must not leave the medium ones hidden behind an empty Low view.
    assert 'if (S.mergeFilter && !all.some((e) => e.confidence === S.mergeFilter)) S.mergeFilter = "";' in script
    assert "CONF.every((c) => count(c)) || S.mergeFilter ?" in script


def test_schedule_times_are_written_only_when_they_changed(script: str) -> None:
    # Saving an unchanged day and time leaves config.toml as it is, for both runs.
    body = script[script.index("const saveKeys = async"):]
    body = body[:body.index("\n    for (const [k, v] of changed)")]
    assert "if (!changed.length)" in body and "return;" in body
    for key in ("weekly_run.weekday", "weekly_run.time", "discovery_run.weekday", "discovery_run.time"):
        assert f'["{key}", ' in script
    assert script.count("v !== was") >= 2


def test_the_discovery_inputs_offer_to_follow_the_weekly_run(script: str) -> None:
    assert "Follow Scheduled ingest (${followDay(dayIn.value)})" in script
    assert "Follow Scheduled ingest (${FOLLOW_TIME})" in script and 'const FOLLOW_TIME = "06:00";' in script
    # Two days before the weekly run: Tuesday gives Sunday.
    assert "(WEEKDAY_NAMES.indexOf(weekly) + 5) % 7" in script
    assert "installed_when" in script and "Install again" in script


def test_done_on_setup_writes_only_the_apps_own_settings(script: str) -> None:
    # Done marks setup finished in the app's settings file; it never writes config.toml.
    handler = script[script.index('$("#setup-done").addEventListener'):]
    handler = handler[:handler.index("\n")]
    assert "saveSettings()" in handler and "configSet" not in handler and "configInit" not in handler


def test_only_actions_hard_to_take_back_get_the_strong_warning(script: str) -> None:
    # Accepting or rejecting a merge, adopting and schedules show their warning in the plain dialog.
    strong = script[script.index("const STRONG = new Set(["):]
    strong = strong[:strong.index("]);")]
    for name in ("ingest.release", "consolidate", "merges.revert", "logs.slim.apply", "alerts.rematch.apply"):
        assert f'"{name}"' in strong
    for name in ("merges.accept", "merges.reject", "ingest.adopt"):
        assert f'"{name}"' not in strong
    assert 'const isRerun = (a) =>' in script and "a.paid === \"always\" || !!batch" in script
    # The plan's "would run:" line is not shown again under the command.
    assert "/^would run\\b/.test(planned.message" in script


def test_control_in_the_sidebar_returns_to_its_main_page(script: str) -> None:
    body = script[script.index("function goTab(tab)"):]
    body = body[:body.index("\n}\n")]
    assert 'view: "home", group: null' in body
    assert 'addEventListener("click", () => goTab(b.dataset.tab))' in script
    assert "goTab(TABS[i])" in script


def test_a_confirm_shows_what_changes_and_the_command_not_its_internals(script: str) -> None:
    # Task, choices, locks and route are in the command; the dialog says only what costs money or usage.
    assert '"Task: "' not in script and '"Locks: "' not in script and '"Route: "' not in script
    assert "Starts model sessions on your subscription." in script


def test_the_app_shows_names_and_counts_with_detail_on_hover(script: str) -> None:
    # Plain names for tasks and runs; papers by title; ids and keys on hover.
    assert "function plainName(action, done)" in script and 'ingest: ["Extracting papers", "Papers extracted"]' in script
    assert "const paperLink = (key, title, tip)" in script and 'wrong_pdf: "wrong PDF"' in script
    assert '"Accept this merge"' in script and '"Revert this consolidate run"' in script


def test_control_groups_open_on_their_everyday_tasks_and_recent_is_gone(script: str) -> None:
    assert "const EVERYDAY = {" in script and "All tasks (${rest} more)" in script
    assert "S.settings.recent" not in script and '"Recent"' not in script
    assert '"runs as a job"' not in script and '"model sessions"' not in script


def test_setup_says_how_many_things_to_fix_and_folds_when_found(script: str) -> None:
    assert "to fix, whenever you like." in script and "Show all ${rows.length} checks" in script
    assert '"Found."' in script and "Still the template's example: set your own." in script
    assert "function firstSentence(text)" in script


def test_control_cards_are_equal_and_output_goes_to_the_running_panel(script: str) -> None:
    # Cards carry no inputs or output; choices open in the start dialog and output at the top of the page.
    assert "function taskDialog(a, preset = {}, mode = \"run\")" in script and "async function runInPanel(" in script
    assert "function runInCard" not in script and "card._out" not in script
    assert '"Show output"' in script and '"Dismiss"' in script and "S.lastOutput" in script


def test_experiments_and_adopting_runs_stay_in_the_terminal(script: str) -> None:
    assert 'const inApp = (a) => a.group !== "experiments" && a.name !== "ingest.adopt";' in script
    assert 'id: "experiments"' not in script


def test_help_is_a_support_centre_with_tasks_in_sections(script: str) -> None:
    for tab in ('"Getting started"', '"How to"', '"Troubleshooting"', '"FAQ"', '"All tasks"'):
        assert tab in script
    assert "function subGroups(l, term)" in script and 'helpAt("trouble", c.name)' in script


def test_settings_from_before_the_rename_are_copied_over_once(script: str) -> None:
    # Only when the new settings file is missing: the old one is read and saved under the new folder. A page
    # with no old name has an empty OLD_SETTINGS, whose read fails like a first run.
    load = script[script.index("async function loadSettings()"):script.index("async function saveSettings()")]
    assert load.index("readFile(SETTINGS") < load.index("readFile(OLD_SETTINGS") < load.index("saveSettings()")
    old = "~/Library/Application Support/" + "lit" + "vault-app/settings.json"
    assert f'OLD_SETTINGS = "{old}"' in script or 'OLD_SETTINGS = "";' in script


def test_every_everyday_task_is_a_catalogue_action_and_write_note_is_on_discovery(script: str) -> None:
    from zotwise.control.actions import actions
    names = {a.name for a in actions()}
    block = script.split("const EVERYDAY = {", 1)[1].split("};", 1)[0]
    listed = re.findall(r'"([a-z_.]+)"', block)
    assert "discovery.note" in block.split("discovery:", 1)[1].split("]", 1)[0]
    assert [n for n in listed if n not in names] == []


def test_dollar_fields_are_prefilled_and_an_auto_runs_total_may_be_any_amount(script: str) -> None:
    # A field the catalogue marks with a config key starts at that key's value.
    assert "p.prefill" in script and "configValue(p.prefill)" in script
    # The whole run's total of an auto run is any amount above 0; a one-off run's cap stays at or under the config cap.
    assert "const wholeRun = /auto_run/.test(a.command || \"\");" in script
    assert "Batch API work needs ${field}" in script and '"usd total" : "usd cap"' in script


def test_the_review_before_a_real_discovery_or_weekly_run_says_it_adds_ticked_papers_first(script: str) -> None:
    body = script[script.index("async function review(a, card, given)"):]
    body = body[:body.index("\n}\n")]
    assert "TICKS_FIRST.has(a.name)" in body
    line = re.search(r"const TICKS_FIRST = new Set\(\[([^\]]*)\]\)", script)
    assert line is not None
    assert {"discovery.run", "discovery_run.now", "weekly_run.now"} == set(re.findall(r'"([a-z_.]+)"', line.group(1)))
    assert "first adds the papers ticked in your weekly, explore, backlog and backfill notes to Zotero" in script


def _config_row(script: str) -> str:
    body = script[script.index("async function renderConfig()"):]
    body = body[body.index("const row = (k) => {"):]
    return body[:body.index("\n  };\n")]


def test_a_setup_key_left_unset_shows_the_value_in_force_as_the_default(script: str) -> None:
    row = _config_row(script)
    # config show's in_force_text is what the code uses for an unset key ("off", "none: the whole library").
    assert 'k.origin === "default"' in row and "k.in_force_text" in row and "(default)" in row


def test_a_moved_or_retired_setup_key_says_so(script: str) -> None:
    row = _config_row(script)
    assert 'k.kind === "moved"' in row and "k.moved_to" in row and 'k.kind === "retired"' in row
    assert "retired and ignored" in row


def test_the_actions_fixture_is_the_catalogue_as_control_actions_json_prints_it() -> None:
    # The rendered-page tests read this file as the app's action list; a stale copy tests an app against help
    # and keys the catalogue no longer has. Regenerate with `zotwise control actions --json`.
    from zotwise.control.actions import actions, groups
    expected = json.loads(json.dumps({"schema": 1, "groups": [g.__dict__ for g in groups()],
                                      "actions": [a.describe() for a in actions()]}, default=str))
    assert json.loads((FIXTURES / "actions.json").read_text(encoding="utf-8")) == expected


# One shape test per app fixture against the code that writes it: the rendered-page tests read these files as
# zotwise's answers, so a fixture that drifts tests the app against output production no longer writes.

def test_the_status_fixture_has_each_sections_keys_and_todays_describe(tmp_path) -> None:
    from zotwise.config import Config
    from zotwise.control.describe import for_sections
    from zotwise.control.status import SECTIONS, STATUS_SCHEMA, snapshot
    snap = json.loads((FIXTURES / "status.json").read_text(encoding="utf-8"))
    (tmp_path / "data").mkdir()
    (tmp_path / "vault").mkdir()
    live = snapshot(Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data"))
    assert set(snap) == set(live) and snap["schema"] == STATUS_SCHEMA
    # The app shows describe as hover text: the fixture carries today's, every key.
    assert snap["describe"] == for_sections(SECTIONS)
    # Keys an empty data folder cannot show: a map file's counts and a waiting proposal's text; and the note
    # holds() gives only when there is no state database. concepts needs a built index, so it is not computed here.
    only_with_data = {"map": {"areas", "groups", "named", "user", "hubs_placed", "by_meaning", "unplaced",
                              "proposal_text"}}
    only_without = {"holds": {"note"}}
    # Only concepts fails on an empty data folder; any other failed section would hide its keys from this check.
    failed = {name: live[name].get("error") for name in SECTIONS if not live[name]["ok"]}
    assert set(failed) <= {"concepts"}, failed
    for name in SECTIONS:
        if name in failed or not isinstance(live[name]["value"], dict):
            continue
        got, want = set(snap[name]["value"]), set(live[name]["value"])
        assert got - want <= only_with_data.get(name, set()), name
        assert want - got <= only_without.get(name, set()), name
    # One level down, where an empty data folder shows nothing: the weekly block, from a seeded weekly log.
    (tmp_path / "data" / "weekly_run.log").write_text(
        "2026-12-01 18:30:05 start: weekly run; pid 51234\n2026-12-01 19:12:40 end: completed\n")
    seeded = snapshot(Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data"), ["last_runs"])
    assert set(snap["last_runs"]["value"]["weekly"]) == set(seeded["last_runs"]["value"]["weekly"])
    d = snap["discovery"]["value"]
    # Every one of these counts rows of the one candidates table.
    for key in ("waiting_for_triage", "held_out_of_weekly", "held_above_bar", "explore_only", "backlog_only",
                "no_identifier"):
        assert d[key] <= d["candidates"], key


def test_the_doctor_fixture_is_what_doctor_json_writes_for_its_checks() -> None:
    from zotwise.doctor import checks as c
    from zotwise.doctor.command import as_json
    got = json.loads((FIXTURES / "doctor.json").read_text(encoding="utf-8"))
    assert got == as_json([c.Check(**row) for row in got["checks"]])


def test_the_config_fixture_has_the_templates_keys_in_order_with_their_comments() -> None:
    # Its values are synthetic (an install's own); the template side, what the template file decides, is not.
    from zotwise.config_file.show import rows
    got = json.loads((FIXTURES / "config.json").read_text(encoding="utf-8"))
    example = ROOT / "config.example.toml"
    want = rows(example, example)
    assert set(got) - {"schema"} == set(want)
    assert [k["key"] for k in got["keys"]] == [k["key"] for k in want["keys"]]
    for mine, theirs in zip(got["keys"], want["keys"]):
        assert set(mine) == set(theirs), mine["key"]
        for field in ("comment", "template_value", "kind", "settable", "moved_to", "models", "efforts"):
            assert mine.get(field) == theirs.get(field), (mine["key"], field)


def test_the_log_fixture_is_what_control_log_json_writes() -> None:
    import io

    from zotwise.control.command import _emit
    got = json.loads((FIXTURES / "log.json").read_text(encoding="utf-8"))
    out = io.StringIO()
    _emit({"job": got["job"], "lines": got["lines"]}, out)
    assert json.loads(out.getvalue()) == got


def test_the_stop_dialog_says_what_a_stopped_weekly_or_discovery_run_writes(script: str) -> None:
    # Read without a browser too: the rendered test needs Chrome, which some machines lack.
    assert "A stopped Scheduled ingest writes its note and a notification saying it was stopped" in script
    assert "A stopped Scheduled discovery writes no note and no notification" in script


def test_the_review_waits_longer_for_a_foreground_twin_than_zotwise_gives_it() -> None:
    # zotwise ends a long foreground read at its limit and then collects what it printed; the app waits past both,
    # so zotwise's own timed-out answer, partial output included, is what the review shows.
    from zotwise.control.jobs import DRAIN_TIMEOUT, LONG_FOREGROUND_TIMEOUT
    found = re.search(r"const runForeground = .*?, (\d+)\);", APP.read_text(encoding="utf-8"))
    assert found is not None and int(found.group(1)) / 1000 > LONG_FOREGROUND_TIMEOUT + DRAIN_TIMEOUT + 5


def test_regroup_is_not_an_everyday_concepts_task(script: str) -> None:
    # Regroup stays under All tasks; a waiting proposal is accepted or rejected in the terminal.
    everyday = script[script.index("const EVERYDAY = {"):]
    everyday = everyday[:everyday.index("\n};")]
    assert '"map.regroup"' not in everyday and '"map.place"' in everyday
    assert "function renderRegroup" not in script and 'id="h-regroup"' not in script
