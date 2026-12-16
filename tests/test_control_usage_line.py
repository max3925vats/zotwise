"""The usage line of `zotwise control status` says how old its reading is and where it came from, whether the
reading is at or over the ingest caps, whether the service was rejecting sessions, and when a window has simply
reset since the reading (a new window, not a missing reading). Temp folders only."""

import json
import os
import time
from pathlib import Path
from typing import Optional

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.describe import DESCRIBE
from zotwise.control.text import status_lines
from zotwise.usage import local


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data, model="claude-model-now")


def _log(path: Path, written: float, five: float, five_resets: float, week: float, week_resets: float,
         state: str = "allowed", resets: Optional[float] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    info = {"status": state, "resetsAt": resets if resets is not None else five_resets,
            "rateLimitType": "five_hour",
            "unifiedWindows": {"five_hour": {"utilization": five, "resetsAt": five_resets},
                               "seven_day": {"utilization": week, "resetsAt": week_resets}}}
    path.write_text(json.dumps({"type": "rate_limit_event", "rate_limit_info": info}) + "\n")
    os.utime(path, (written, written))


def _usage_line(cfg: Config) -> str:
    return next(line for line in status_lines(status.snapshot(cfg, ["usage"])) if line.startswith("usage:"))


def test_the_line_gives_the_readings_age_and_the_kind_of_log(cfg: Config) -> None:
    now = time.time()
    _log(cfg.data_dir / "logs" / "map" / "20261213T152343Z.log", now - 8 * 3600, 0.1, now + 3600, 0.3,
         now + 86400)
    u = status.usage(cfg)
    assert u["from_log"]["source"] == "map" and u["from_log"]["age_hours"] == pytest.approx(8, abs=0.1)
    assert "from a map log last written 8 h ago" in _usage_line(cfg)


def test_an_extraction_session_log_is_named_as_one(cfg: Config) -> None:
    now = time.time()
    _log(cfg.data_dir / "logs" / "0.6.1" / "ABCD1234.log", now - 120, 0.1, now + 3600, 0.3, now + 86400)
    assert "from an extraction log last written 2 min ago" in _usage_line(cfg)


def test_a_reading_at_or_over_the_ingest_weekly_cap_says_so(cfg: Config) -> None:
    now = time.time()
    _log(cfg.data_dir / "logs" / "map" / "m.log", now - 60, 0.1, now + 3600, 0.8, now + 86400)
    u = status.usage(cfg)
    assert u["over"]["ingest"] == ["weekly"]
    line = _usage_line(cfg)
    assert "weekly 80.0%" in line and "over the ingest weekly cap" in line
    _log(cfg.data_dir / "logs" / "map" / "m.log", now - 30, 0.1, now + 3600, 0.5, now + 86400)
    assert status.usage(cfg)["over"]["ingest"] == [] and "over the" not in _usage_line(cfg)


def test_a_current_rejection_names_when_it_lifts(cfg: Config) -> None:
    now = time.time()
    lifts = now + 2 * 3600
    _log(cfg.data_dir / "logs" / "map" / "m.log", now - 60, 1.0, lifts, 0.5, now + 86400, state="rejected",
         resets=lifts)
    u = status.usage(cfg)
    assert u["rejected"] and u["rejected_until"] == local(int(lifts))
    assert f"rejected until {local(int(lifts))}" in _usage_line(cfg)


def test_a_window_that_reset_since_the_reading_is_a_new_window_not_a_missing_reading(cfg: Config) -> None:
    now = time.time()
    _log(cfg.data_dir / "logs" / "map" / "m.log", now - 8 * 3600, 0.9, now - 3 * 3600, 0.8, now + 86400)
    u = status.usage(cfg)
    assert u["state"] == "current"
    assert u["five_hour"]["pct"] is None and u["five_hour"]["reset_since_reading"] is True
    assert u["weekly"]["reset_since_reading"] is False
    line = _usage_line(cfg)
    assert "5-hour reset since the reading" in line and "unknown" not in line
    assert "reset since the reading" in DESCRIBE["usage.five_hour.pct"]
    assert "at least one" in DESCRIBE["usage.state"]
