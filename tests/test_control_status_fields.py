"""Status fields that explain themselves: refusal counts split by what they mean, papers on another model named
against the configured one, usage with a "no current reading" state, schedules with no next run when not
installed, and a describe entry for every field. Temp folders only."""

import json
import os
import time
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.describe import DESCRIBE
from zotwise.control.text import holds_lines, status_lines


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data, model="claude-model-now")


def _state(**over: Any) -> Dict[str, Any]:
    # extracted_keys is always there when a state database is: corpus() counts extracted papers from it.
    base: Dict[str, Any] = {"held": [], "refusal_held": [], "wrong_pdf": [], "shared_pdf": [], "refused": [],
                            "other_model": [], "latest_extraction_model": {}, "extracted_keys": set()}
    return {**base, **over}


@pytest.fixture
def refused_corpus(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> Config:
    """Three refused papers: two extracted since (one on another model, its hold flag still set), one waiting
    and held; and one paper on another model never refused."""
    refused = [
        {"item_key": "AAAA0001", "model": "claude-model-now", "count": 3, "last_reason": "refused", "held": 1,
         "extracted": True},
        {"item_key": "AAAA0002", "model": "claude-model-now", "count": 1, "last_reason": "refused", "held": 0,
         "extracted": True},
        {"item_key": "AAAA0003", "model": "claude-model-now", "count": 3, "last_reason": "refused", "held": 1,
         "extracted": False},
    ]
    fake = _state(refused=refused, refusal_held=[("AAAA0003", ["claude-model-now"])],
                  extracted_keys={"AAAA0001", "AAAA0002", "BBBB0001"},
                  other_model=["AAAA0001", "BBBB0001"],
                  latest_extraction_model={"AAAA0001": "claude-model-old", "AAAA0002": "claude-model-now",
                                           "BBBB0001": "claude-model-old"})
    monkeypatch.setattr(status, "_state", lambda _cfg: fake)
    monkeypatch.setattr(status, "_waiting", lambda *_a: 0)
    return cfg


def test_refusal_counts_say_which_refusals_they_mean(refused_corpus: Config) -> None:
    p = status.corpus(refused_corpus)["papers"]
    assert (p["refused_waiting"], p["refused_then_extracted"], p["ever_refused"]) == (1, 2, 3)
    assert p["on_hold"] == 1 and p["on_hold_by_kind"]["refusals"] == 1
    assert "refused" not in p and "other_model" not in p


def test_other_model_is_named_against_the_configured_one(refused_corpus: Config) -> None:
    p = status.corpus(refused_corpus)["papers"]
    assert p["extracted_with_other_model"] == 2 and p["configured_model"] == "claude-model-now"
    assert p["extracted_with_other_model_and_refused_before"] == 1
    assert p["refusal_fallback"] == []


def test_an_extracted_paper_is_history_not_a_hold(refused_corpus: Config) -> None:
    rows = {r["key"]: r for r in status.holds(refused_corpus)["refusals_ever"]}
    assert rows["AAAA0001"]["extracted_since"] is True and rows["AAAA0001"]["held_now"] is False
    assert rows["AAAA0001"]["extracted_with"] == "claude-model-old"
    assert rows["AAAA0003"]["held_now"] is True and rows["AAAA0003"]["extracted_with"] is None
    assert "1 still waiting, 2 extracted since" in "\n".join(holds_lines(status.holds(refused_corpus)))


def test_the_text_never_says_fallback_unless_one_is_set(refused_corpus: Config) -> None:
    snap = status.snapshot(refused_corpus, ["corpus"])
    text = "\n".join(status_lines(snap))
    assert "refusal fallback off" in text
    assert "refusals at this skill version: 1 not extracted, 2 extracted (at any version) (3 in all)" in text


def _session_log(path: Path, resets: float, when: float, five: float = 0.2, week: float = 0.4) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    event = {"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "resetsAt": resets,
             "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": resets},
                                "seven_day": {"utilization": week, "resetsAt": resets}}}}
    path.write_text(json.dumps(event) + "\n")
    os.utime(path, (when, when))


def test_usage_with_no_log_is_none_never_zero(cfg: Config) -> None:
    u = status.usage(cfg)
    assert u["state"] == "none" and u["five_hour"]["pct"] is None and u["weekly"]["pct"] is None


def test_a_reading_past_its_reset_is_stale(cfg: Config) -> None:
    now = time.time()
    _session_log(cfg.data_dir / "logs" / "summaries" / "a.log", now - 3600, now - 7200)
    u = status.usage(cfg)
    assert u["state"] == "stale" and u["five_hour"]["pct"] is None and u["weekly"]["resets"] is None
    assert u["from_log"]["kind"] == "production" and u["from_log"]["written"]
    assert "no recent usage reading" in "\n".join(status_lines(status.snapshot(cfg, ["usage"])))


def test_a_reading_with_a_future_reset_is_current(cfg: Config) -> None:
    now = time.time()
    _session_log(cfg.data_dir / "out" / "s.log", now + 3600, now - 60, five=0.25, week=0.5)
    u = status.usage(cfg)
    assert u["state"] == "current" and u["five_hour"]["pct"] == 25.0 and u["weekly"]["pct"] == 50.0
    assert u["five_hour"]["resets"]


def test_an_experiment_reading_counts_only_when_newer_than_every_production_log(cfg: Config) -> None:
    from zotwise.usage import Thresholds, reading
    now = time.time()
    experiment = cfg.data_dir / "experiments" / "x" / "e.log"
    _session_log(experiment, now + 3600, now - 600, five=0.95)
    assert status.usage(cfg)["from_log"]["kind"] == "experiment"
    # While it is the newest, the cap check reads it too: 95 percent of the 5-hour window stops a new session.
    assert reading(cfg.data_dir, now)["log"] == str(experiment)
    assert Thresholds().stop_reason(cfg.data_dir, now) is not None
    # A production session log written later, even one without a reading, retires the experiment's reading for
    # the status and for every cap check alike, so a run never stops or starts on a reading the status does not
    # show.
    later = cfg.data_dir / "logs" / "summaries" / "today.log"
    later.parent.mkdir(parents=True)
    later.write_text("no reading here\n")
    old = cfg.data_dir / "logs" / "summaries" / "old.log"
    _session_log(old, now - 3600, now - 7200)
    u = status.usage(cfg)
    assert u["from_log"]["kind"] == "production" and u["state"] == "stale"
    assert reading(cfg.data_dir, now)["log"] == str(old)
    assert Thresholds().stop_reason(cfg.data_dir, now) is None


def test_logs_that_are_not_session_logs_never_end_or_replace_a_reading(cfg: Config) -> None:
    from zotwise.usage import reading
    now = time.time()
    experiment = cfg.data_dir / "experiments" / "x" / "e.log"
    _session_log(experiment, now + 3600, now - 600, five=0.95)
    # Written after the experiment's session: the ask server's daily log, a run log, a control job's log and
    # the scripts' own logs. None of them is a session, so none says production work has logged since.
    for rel in ("logs/ask/2026-12-14.log", "logs/runs/20261214T120000Z-status.log", "logs/control/j1.log",
                "weekly_run.log", "auto_run.log", "logs/weekly_launchd.log"):
        path = cfg.data_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("2026-12-14 12:00:00 a line, no reading\n")
        os.utime(path, (now - 60, now - 60))
    u = status.usage(cfg)
    assert u["from_log"]["kind"] == "experiment" and u["five_hour"]["pct"] == 95.0
    assert reading(cfg.data_dir, now)["log"] == str(experiment)


def test_an_uninstalled_agent_has_no_next_run_and_names_its_fix(cfg: Config, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    (tmp_path / "home" / "Library" / "LaunchAgents").mkdir(parents=True)
    value = status.schedules(cfg)
    assert value["sunday"]["next"] is None and value["sunday"]["fix"] == "scripts/discovery_run.sh --install"
    assert value["weekly"]["next"] is None and value["weekly"]["fix"] == "scripts/weekly_run.sh --install"


def test_every_status_field_has_a_describe_entry(refused_corpus: Config) -> None:
    snap = status.snapshot(refused_corpus)
    # concepts needs a built index, which a temp folder has not; any other section that failed is a bug here, not a
    # section to skip.
    failed = {name: snap[name].get("error") for name in status.SECTIONS if not snap[name]["ok"]}
    assert set(failed) <= {"concepts"}, failed
    for name in status.SECTIONS:
        if name in failed:
            continue
        value = snap[name]["value"]
        fields = {f"{name}.{k}" for k in value} if isinstance(value, dict) else {name}
        for field in fields:
            # A field is covered by its own entry, a parent's, or (for nested blocks) a child's.
            covered = any(field == k or field.startswith(k + ".") or k.startswith(field + ".") for k in DESCRIBE)
            assert covered, field
    assert set(snap["describe"]) <= set(DESCRIBE)


def test_merges_lists_pending_ids_and_revertable_runs(cfg: Config) -> None:
    from zotwise.consolidate.store import append_entries, review_path
    append_entries(review_path(cfg), [{"id": "20261201T000000Z-1", "absorb_into": "alpha", "absorb": ["beta"],
                                       "confidence": "medium", "reason": "same thing", "evidence": ["K1"]}])
    append_entries(cfg.merges_path, [{"absorb_into": "gamma", "absorb": ["delta"], "decided_by": "pass2-R1"},
                                     {"absorb_into": "eps", "absorb": ["zeta"], "decided_by": "pass2-R1"},
                                     {"absorb_into": "eta", "absorb": ["theta"], "decided_by": "hand"}])
    value = status.merges(cfg)
    assert [m["id"] for m in value["pending"]] == ["20261201T000000Z-1"]
    assert "beta" in value["pending"][0]["what"] and value["pending"][0]["confidence"] == "medium"
    assert value["runs"] == [{"run_id": "R1", "applied": 2}]


def test_a_schedule_reports_its_source_and_the_time_it_was_installed_with(cfg: Config, tmp_path: Path,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    import plistlib

    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    # Installed for Saturday 06:00 while the config (empty [discovery_run]) says Sunday 06:00.
    (agents / "com.zotwise.discovery.plist").write_bytes(plistlib.dumps(
        {"Label": "com.zotwise.discovery", "StartCalendarInterval": {"Weekday": 6, "Hour": 6, "Minute": 0}}))
    value = status.schedules(cfg)["sunday"]
    assert value["when"] == "Sunday 06:00" and value["source"] == "weekly run"
    assert value["installed_when"] == "Saturday 06:00" and "T06:00" in value["next"]
    assert value["fix"] == "scripts/discovery_run.sh --install"


def test_a_schedule_time_without_a_space_gives_no_next_run(cfg: Config, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.zotwise.discovery.plist").write_bytes(b"not a plist")
    monkeypatch.setattr(status, "configured_when", lambda _cfg, _name: "Sunday")
    value = status.schedules(cfg)["sunday"]
    assert value["installed"] and value["next"] is None and value["when"] == "Sunday"
