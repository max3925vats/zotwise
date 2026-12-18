"""`zotwise control` on a temp config: help, actions, the read-only commands and start without --yes. Nothing
here runs a real command: start is only checked, never executed."""

import io
import json
from pathlib import Path

import pytest

from zotwise.config import Config
from zotwise.control import command
from zotwise.control.actions import actions


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    made = Config(vault_root=tmp_path / "vault", data_dir=data)
    monkeypatch.setattr(command, "load_config", lambda: made)
    return made


def _run(argv: list[str]) -> tuple[int, str]:
    out = io.StringIO()
    code = command.control_main(argv, out)
    return code, out.getvalue()


def test_help_lists_the_groups() -> None:
    code, text = _run(["help"])
    assert code == 0 and "papers:" in text and "upkeep:" in text


def test_help_for_one_action_has_its_warning_parameters_and_command_help() -> None:
    code, text = _run(["help", "merges.accept"])
    assert code == 0
    assert "warning:" in text and "parameters (--param NAME=VALUE):" in text
    assert "usage: zotwise merges accept" in text


def test_help_json_for_an_action() -> None:
    code, text = _run(["help", "ingest.dry_run", "--json"])
    found = json.loads(text)
    assert code == 0 and found["schema"] == 1 and found["name"] == "ingest.dry_run"
    assert found["chat"] is True and "usage: zotwise ingest" in found["command_help"]


def test_help_for_an_unknown_action_says_what_is_near() -> None:
    code, text = _run(["help", "ingest.dryrun"])
    assert code == 2 and "did you mean ingest.dry_run" in text


def test_actions_json_and_the_chat_filter() -> None:
    _, text = _run(["actions", "--json"])
    found = json.loads(text)
    assert found["schema"] == 1 and len(found["actions"]) == len(actions())
    _, chat = _run(["actions", "--chat", "--json"])
    assert {a["name"] for a in json.loads(chat)["actions"]} == {a.name for a in actions() if a.chat}


def test_an_unknown_subcommand_says_what_is_near() -> None:
    with pytest.raises(SystemExit) as exc:
        command.control_main(["statsu"], io.StringIO())
    assert exc.value.code == 2


def test_status_json_on_an_empty_data_folder(cfg: Config) -> None:
    code, text = _run(["status", "--json"])
    found = json.loads(text)
    assert code == 0 and found["schema"] == 2 and found["locks"]["ok"]


def test_status_lines_end_with_a_result(cfg: Config) -> None:
    code, text = _run(["status"])
    lines = text.splitlines()
    assert code == 0 and lines[0].startswith("zotwise ") and lines[1] == "locks: free"
    # A render zotwise has no record of reads "not recorded yet", never "None"; the text ends with its key.
    assert "last render not recorded yet" in text and "last render None" not in text
    assert lines[-1] == "(what each number means: -v, or the describe block of --json)"


def test_jobs_log_and_holds_when_there_is_nothing(cfg: Config) -> None:
    assert _run(["jobs"]) == (0, "no control jobs yet\n")
    code, text = _run(["log", "20261208T1502Z-ingest"])
    assert code == 1 and "no control job" in text
    assert _run(["holds"])[1].strip() == "no holds"


def test_report_with_no_note_yet(cfg: Config) -> None:
    code, text = _run(["report", "weekly", "--json"])
    assert code == 1 and json.loads(text)["path"] is None


def test_report_prints_the_last_runs_own_note(cfg: Config) -> None:
    runs = cfg.vault_root / str(cfg.runs_dir)
    runs.mkdir(parents=True)
    note = runs / "Weekly run 2026-12-01.md"
    note.write_text("# Scheduled ingest 2026-12-01\nall fine\n")
    (cfg.data_dir / "weekly_run.log").write_text(
        f"2026-12-01 18:30:02 start: weekly run\n2026-12-01 18:31:34 note: {note}\n"
        "2026-12-01 18:31:34 end: completed\n")
    code, text = _run(["report", "weekly"])
    assert code == 0 and "all fine" in text


def test_start_without_yes_prints_what_it_would_run_and_runs_nothing(cfg: Config) -> None:
    code, text = _run(["start", "ingest", "--param", "limit=3"])
    assert code == 0
    assert "would run:" in text and "ingest" in text and "--route subscription" in text
    assert not (cfg.data_dir / "control" / "jobs").exists()


def test_start_names_the_warning_of_a_destructive_action(cfg: Config) -> None:
    code, text = _run(["start", "merges.accept", "--param", "ids=20261201T120000Z-3"])
    assert code == 0 and "warning:" in text


def test_start_refused_over_the_cap_exits_1(cfg: Config) -> None:
    code, text = _run(["start", "ingest", "--param", "limit=999", "--json"])
    found = json.loads(text)
    assert code == 1 and found["outcome"] == "refused" and "max_papers" in found["message"]


def test_a_param_without_equals_is_refused(cfg: Config) -> None:
    with pytest.raises(SystemExit) as exc:
        command.control_main(["start", "ingest", "--param", "limit"], io.StringIO())
    assert exc.value.code == 2


def test_a_param_given_twice_collects_a_list() -> None:
    assert command._params(["items=AAAA1111", "items=BBBB2222", "limit=2"]) == {
        "items": ["AAAA1111", "BBBB2222"], "limit": "2"}


def test_stop_of_an_unknown_job_is_refused(cfg: Config) -> None:
    code, text = _run(["stop", "20261208T1502Z-ingest", "--json"])
    assert code == 1 and json.loads(text)["outcome"] == "refused"


def test_a_timed_out_start_prints_its_own_line_and_exits_1(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    from zotwise.control.jobs import Outcome
    monkeypatch.setattr(command.jobs_mod, "start", lambda *a, **k: Outcome(
        "timed_out", "db.status timed out after 120 s; the command ran partly", "db.status"))
    code, text = _run(["start", "db.status", "--yes"])
    assert code == 1 and "timed out" in text and "ran partly" in text


def test_the_calibrate_sample_is_refused_below_two_as_the_command_refuses_it() -> None:
    # `zotwise check calibrate --sample 1` is refused (the random pair needs another paper), so the catalogue must
    # not offer 1: the app would start a run that fails at once.
    from zotwise.control.actions import find
    from zotwise.control.model import ParamError
    action = find("check.calibrate")
    with pytest.raises(ParamError):
        action.argv({"sample": 1}, {}, [])
    argv, _ = action.argv({"sample": 2}, {}, [])
    assert argv[-2:] == ["--sample", "2"]


def test_a_parked_action_says_so_in_the_list_and_in_its_group(cfg: Config) -> None:
    code, text = _run(["actions"])
    line = next(x for x in text.splitlines() if x.strip().startswith("ask.bench.index "))
    assert code == 0 and "parked" in line
    code, text = _run(["help", "experiments"])
    line = next(x for x in text.splitlines() if x.strip().startswith("ask.bench.index:"))
    assert code == 0 and line.endswith("(parked)")
