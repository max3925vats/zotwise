"""The control status snapshot: each section from temp stores, a failing section leaving the others whole, and
holds listed with the action that clears each. Nothing here reaches the real data folder."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Iterator

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.ingest import state as st
from zotwise.ingest.skill import skill_version

REAL_POPEN = subprocess.Popen


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data)


@pytest.fixture
def live_pid(monkeypatch: pytest.MonkeyPatch) -> Iterator[int]:
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    yield proc.pid
    proc.kill()
    proc.wait()


def test_snapshot_has_every_section_and_a_schema(cfg: Config) -> None:
    snap = status.snapshot(cfg)
    assert snap["schema"] == 2
    assert set(status.SECTIONS) <= set(snap)
    for name in status.SECTIONS:
        assert set(snap[name]) in ({"ok", "value"}, {"ok", "error"}), name


def test_only_named_sections_are_computed(cfg: Config) -> None:
    snap = status.snapshot(cfg, ["locks", "notes"])
    assert set(snap) == {"schema", "taken", "locks", "notes", "describe"}
    assert {k.split(".")[0] for k in snap["describe"]} == {"locks", "notes"}


def test_a_failing_section_reports_its_error_and_the_rest_still_fill(cfg: Config,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(_cfg: Config) -> None:
        raise RuntimeError("store unreadable")
    monkeypatch.setitem(status.SECTIONS, "corpus", broken)
    snap = status.snapshot(cfg)
    assert snap["corpus"] == {"ok": False, "error": "RuntimeError: store unreadable"}
    assert snap["locks"]["ok"] and snap["schedules"]["ok"] and snap["notes"]["ok"]


def test_free_locks_read_as_none(cfg: Config) -> None:
    value = status.locks(cfg)
    assert value["library"] is None and value["discovery"] is None


def test_a_held_lock_names_its_holder(cfg: Config, live_pid: int) -> None:
    (cfg.data_dir / "library.lock").write_text(f"pid {live_pid} ingest 20261208T150200Z\n")
    value = status.locks(cfg)
    assert value["library"]["holder"].endswith("ingest 20261208T150200Z")
    assert value["library"]["since"]
    assert value["discovery"] is None


def test_the_last_weekly_block_is_read(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(
        "2026-11-24 18:30:01 start: weekly run\n2026-11-24 19:02:00 end: failed\n"
        "2026-12-01 18:30:02 start: weekly run\n2026-12-01 18:31:34 note: Runs/2026-12-01.md\n"
        "2026-12-01 18:31:34 end: completed\n")
    (cfg.vault_root / "Runs").mkdir()
    (cfg.vault_root / "Runs" / "2026-12-01.md").write_text("weekly note")
    weekly = status.last_runs(cfg)["weekly"]
    assert weekly["started"] == "2026-12-01 18:30:02"
    # A note the log names relative to the vault is given whole, like the absolute one the script writes.
    assert weekly["outcome"] == "completed" and weekly["note"] == str(cfg.vault_root / "Runs/2026-12-01.md")


def test_no_logs_means_no_last_runs(cfg: Config) -> None:
    runs = status.last_runs(cfg)
    assert runs["weekly"] is None and runs["auto_run"] is None and runs["sunday"] is None


def test_usage_names_every_task_cap_and_its_source(cfg: Config) -> None:
    value = status.usage(cfg)
    assert value["state"] == "none" and value["from_log"] is None
    assert {"ingest", "summaries", "triage"} <= set(value["caps"])
    assert value["caps"]["ingest"]["five_hour_source"]


def test_holds_come_with_the_action_that_clears_them(cfg: Config) -> None:
    conn = st.connect(cfg.data_dir / "state.sqlite")
    version = skill_version()
    for _ in range(st.HOLD_AFTER):
        st.record_failure(conn, "ABCD1234", version, "timeout")
    for _ in range(st.HOLD_AFTER_REFUSALS):
        st.record_refusal(conn, "WXYZ5678", version, "claude-model-x", "refused")
    conn.close()
    value = status.holds(cfg)
    by_key = {h["key"]: h for h in value["holds"]}
    assert by_key["ABCD1234"]["kind"] == "failures"
    assert "timeout" in by_key["ABCD1234"]["reason"]
    assert by_key["ABCD1234"]["clear_with"] == "ingest.clear_hold"
    assert by_key["WXYZ5678"]["kind"] == "refusals"
    assert "claude-model-x" in by_key["WXYZ5678"]["reason"]
    assert [r["key"] for r in value["refusals_ever"]] == ["WXYZ5678"]
    assert value["refusals_ever"][0]["held_now"] is True


def test_every_clear_action_names_a_real_catalogue_entry(cfg: Config) -> None:
    from zotwise.control.actions import find
    for name in ("ingest.clear_hold", "ingest.release"):
        assert find(name).name == name
    assert find("ingest.refused").name == "ingest.refused"


def test_holds_carry_the_title_from_the_inventory(cfg: Config) -> None:
    import json

    conn = st.connect(cfg.data_dir / "state.sqlite")
    for _ in range(st.HOLD_AFTER):
        st.record_failure(conn, "ABCD1234", skill_version(), "timeout")
    conn.close()
    assert status.holds(cfg)["holds"][0]["title"] is None
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps(
        {"items": [{"item_key": "ABCD1234", "title": "Salt-tolerant ligands"}], "collections": []}))
    assert status.holds(cfg)["holds"][0]["title"] == "Salt-tolerant ligands"


def test_holds_without_a_state_database(cfg: Config) -> None:
    assert status.holds(cfg)["holds"] == []


def test_waiting_follows_the_queue_rule(cfg: Config) -> None:
    from conftest import zotero_item
    cfg.zotero_out_dir.mkdir(parents=True)
    # Items as the inventory writes them: one article with its one stored PDF (queued), one web page (never).
    items = [zotero_item("AAAA1111", "Salt-tolerant ligands", [("Ann", "Lee")], 2021),
             zotero_item("BBBB2222", "A web page", [], None, item_type="webpage", attachment_key=None)]
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": items, "collections": []}))
    assert status._waiting(cfg, set(), set()) == 1
    assert status._waiting(cfg, set(), {"AAAA1111"}) == 0


def test_no_inventory_means_unknown_waiting(cfg: Config) -> None:
    assert status._waiting(cfg, set(), set()) is None


def test_next_run_is_the_coming_weekday() -> None:
    tuesday_noon = datetime(2026, 12, 8, 12, 0).astimezone()
    assert status._next("Tuesday", "18:30", tuesday_noon).startswith("2026-12-08T18:30")
    assert status._next("Tuesday", "09:00", tuesday_noon).startswith("2026-12-15T09:00")
    assert status._next("Sunday", "06:00", tuesday_noon).startswith("2026-12-13T06:00")


def test_schedules_report_installed_from_the_launch_agents(cfg: Config, tmp_path: Path,
                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    import plistlib
    (agents / "com.zotwise.weekly.plist").write_bytes(plistlib.dumps(
        {"Label": "com.zotwise.weekly", "StartCalendarInterval": {"Weekday": 2, "Hour": 18, "Minute": 30}}))
    value = status.schedules(cfg)
    assert value["weekly"]["installed"] is True and value["sunday"]["installed"] is False
    # The next start comes from the time the agent was installed with.
    assert value["weekly"]["installed_when"] == "Tuesday 18:30" and "T18:30" in value["weekly"]["next"]


def test_notes_are_the_runs_own_never_the_newest_file(cfg: Config) -> None:
    runs = cfg.vault_root / str(cfg.runs_dir)
    runs.mkdir(parents=True)
    (runs / "2026-12-01.md").write_text("b")
    notes = status.notes(cfg)
    assert notes["weekly"] is None and notes["weekly_state"] == "no weekly run yet"
    assert notes["sunday"] is None and notes["sunday_state"] == "no discovery run yet"


def test_running_control_jobs_only(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # The state check asks `ps` for the recorded pid's start time.
    monkeypatch.setattr(subprocess, "Popen", REAL_POPEN)
    from zotwise.control import records
    records.save_job(cfg.data_dir, {"id": "20261208T1502Z-ingest", "action": "ingest", "pid": 999999,
                                    "process_start": "never"})
    assert status.jobs(cfg) == []


def test_one_status_read_asks_ps_once_per_job(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # A job with no exit file is checked with `ps`; the app reads status every 30 seconds, so one check each.
    from zotwise.control import records
    calls: list = []

    def fake_start(pid: int) -> str:
        calls.append(pid)
        return "then"

    monkeypatch.setattr(records, "process_start", fake_start)
    records.save_job(cfg.data_dir, {"id": "20261208T1502Z-ingest", "action": "ingest", "pid": 4242,
                                    "process_start": "then"})
    value = status.jobs(cfg)
    assert [j["state"] for j in value] == ["running"] and calls == [4242]


def test_a_bad_nightly_time_leaves_the_next_run_empty(cfg: Config, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    # A hand-edited time must not take the whole schedules section (and the chat's status) down with a traceback.
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    from zotwise.launch_agents import NIGHTLY
    (agents / f"{NIGHTLY[1]}.plist").write_text("<plist/>")
    bad = Config(vault_root=cfg.vault_root, data_dir=cfg.data_dir, discovery_collect_time="half past six")
    value = status.nightly_schedule(bad, datetime(2026, 12, 8, 12, 0).astimezone())
    assert value["installed"] is True and value["next"] is None


def test_an_installed_agent_whose_time_cannot_be_read_offers_its_fix(cfg: Config, tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    # Installed with no readable start time: launchd may start it at any time, so reinstalling is the fix.
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.zotwise.weekly.plist").write_text("<plist/>")
    from zotwise.launch_agents import AGENTS, NIGHTLY
    (agents / f"{NIGHTLY[1]}.plist").write_text("<plist/>")
    value = status.schedules(cfg)
    weekly_install = next(install for name, _l, _w, install in AGENTS if name == "weekly")
    assert value["weekly"]["installed_when"] is None and value["weekly"]["fix"] == weekly_install
    # Its next start is unknown: the config's time is not the time launchd starts it at.
    assert value["weekly"]["next"] is None and value["collect"]["next"] is None
    if cfg.discovery_collect_nightly:
        assert value["collect"]["fix"] == NIGHTLY[3]
    from zotwise.control.text import status_lines
    lines = status_lines({"schedules": {"ok": True, "value": value}})
    weekly = next(line for line in lines if line.startswith("schedule weekly"))
    assert "next unknown" in weekly and "None" not in weekly and weekly_install in weekly


def test_a_snapshot_reads_the_last_runs_once(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # Each read opens discovery.sqlite and scans the run logs for waits; the notes use the same answer.
    calls: list = []
    real = status.last_runs

    def counted(c: Config):
        calls.append(1)
        return real(c)
    monkeypatch.setitem(status.SECTIONS, "last_runs", counted)
    monkeypatch.setattr(status, "last_runs", counted)
    snap = status.snapshot(cfg, ["last_runs", "notes"])
    assert snap["notes"]["ok"] and len(calls) == 1


def test_a_weekly_note_that_is_gone_is_not_given_as_the_runs_note(cfg: Config) -> None:
    (cfg.data_dir / "weekly_run.log").write_text(
        "2026-12-01 18:30:02 start: weekly run\n2026-12-01 18:31:34 note: Runs/2026-12-01.md\n"
        "2026-12-01 18:31:34 end: completed\n")
    assert status.last_runs(cfg)["weekly"]["note"] is None
    notes = status.notes(cfg)
    assert notes["weekly"] is None and notes["weekly_state"] == "the last run's note is no longer in the vault"


def test_the_latest_extraction_model_skips_a_rerun_set_aside(cfg: Config) -> None:
    # A rerun whose JSON went to _invalid/ left the earlier JSON in place: that one's model is the paper's.
    conn = st.connect(cfg.data_dir / "state.sqlite")
    version = skill_version()
    base = {"run_id": "r", "item_key": "ABCD1234", "skill_version": version, "effort": "high",
            "sha256_zotero": None, "sha256_read": None, "extracted_at": "2026-12-01T00:00:00Z", "reason": None}
    st.record_extraction(conn, {**base, "json_path": f"out/{version}/ABCD1234.json",
                                "model_requested": "claude-model-old", "models_served": ["claude-model-old"],
                                "model_mismatch": 0, "outcome": "ok"})
    st.record_extraction(conn, {**base, "json_path": f"out/{version}/_invalid/ABCD1234.20261202.json",
                                "model_requested": "claude-model-new", "models_served": ["claude-model-x"],
                                "model_mismatch": 1, "outcome": "model_mismatch"})
    conn.close()
    s = status._state(Config(vault_root=cfg.vault_root, data_dir=cfg.data_dir, model="claude-model-new"))
    assert s is not None
    assert s["latest_extraction_model"] == {"ABCD1234": "claude-model-old"}
    assert s["other_model"] == ["ABCD1234"]
