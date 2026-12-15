"""The smaller lines of `zotwise control status`, each pinned to what it counts: the age of what "waiting" and "on
hold" are read from, one definition of "extracted" for the count and the hold filters, summaries due without the
refused hubs, the equations an extraction left empty split by what became of them, and a schedule installed at
another time than the config's. Temp folders and fakes only."""

import os
import time
from pathlib import Path
from typing import Any, Dict, List

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.text import status_lines


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    return Config(vault_root=tmp_path / "vault", data_dir=data, model="claude-model-now")


def _state(**over: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {"held": [], "refusal_held": [], "wrong_pdf": [], "shared_pdf": [], "refused": [],
                            "other_model": [], "latest_extraction_model": {}, "extracted_keys": set()}
    return {**base, **over}


def _text(cfg: Config, sections: List[str]) -> str:
    return "\n".join(status_lines(status.snapshot(cfg, sections)))


def test_extracted_and_the_hold_filters_use_the_same_set(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # A JSON on disk that the ingest does not count as extracted (invalid, or an unkept current-version one) is not
    # extracted here either, so its wrong-PDF hold still shows.
    fake = _state(extracted_keys={"KEPT0001"}, wrong_pdf=[{"item_key": "LOOSE001", "score": 40, "checked_at": "x"}],
                  shared_pdf=["SHARE001"])
    monkeypatch.setattr(status, "_state", lambda _cfg: fake)
    monkeypatch.setattr(status, "_waiting", lambda *_a: 0)
    import zotwise.render.corpus as rc
    # The disk holds both JSONs: a count taken from the files instead of the state's set would read 2.
    monkeypatch.setattr(rc, "newest_per_key", lambda _out: [Path("KEPT0001.json"), Path("LOOSE001.json")])
    p = status.corpus(cfg)["papers"]
    assert p["extracted"] == 1
    assert p["on_hold_by_kind"]["wrong_pdf"] == 1 and p["on_hold_by_kind"]["shared_pdf"] == 1


def test_without_a_state_database_every_json_on_disk_counts(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    # No state database means no kept extraction to tell apart, so the files are all there is to count.
    monkeypatch.setattr(status, "_state", lambda _cfg: None)
    monkeypatch.setattr(status, "_waiting", lambda *_a: 0)
    import zotwise.render.corpus as rc
    monkeypatch.setattr(rc, "newest_per_key", lambda _out: [Path("KEPT0001.json"), Path("LOOSE001.json")])
    p = status.corpus(cfg)["papers"]
    assert p["extracted"] == 2 and p["on_hold"] == 0


def test_waiting_and_on_hold_say_how_old_their_sources_are(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(status, "_state", lambda _cfg: _state())
    monkeypatch.setattr(status, "_waiting", lambda *_a: 40)
    inv = cfg.zotero_out_dir / "inventory.json"
    inv.parent.mkdir(parents=True)
    inv.write_text('{"items": []}')
    then = time.time() - 20 * 3600
    os.utime(inv, (then, then))
    state = cfg.data_dir / "state.sqlite"
    state.write_text("")
    os.utime(state, (time.time() - 2 * 3600,) * 2)
    p = status.corpus(cfg)["papers"]
    assert p["inventory_age_hours"] == pytest.approx(20, abs=0.1)
    assert p["state_age_hours"] == pytest.approx(2, abs=0.1)
    text = _text(cfg, ["corpus"])
    assert "40 waiting (Zotero snapshot 20 h old)" in text and "0 on hold (state 2 h old)" in text


def test_concept_lines_say_what_they_leave_out(cfg: Config, monkeypatch: pytest.MonkeyPatch) -> None:
    import zotwise.equations.due as due
    import zotwise.summaries.run as srun

    class Plan:
        nulls = list(range(330))
        due = list(range(8))
        stored = list(range(300))
        no_page = list(range(12))
        no_pdf = list(range(10))
        held = []

    # _plan's tuple: lib, current, due, moves, held, direct, marks; held and direct are the refused hubs.
    monkeypatch.setattr(srun, "_plan", lambda *_a: (None, None, list(range(32)), {}, [1, 2], [3], {}))
    monkeypatch.setattr(due, "plan", lambda *_a, **_k: Plan())
    import zotwise.consolidate.store as cs
    monkeypatch.setattr(cs, "read_entries", lambda _p: [])
    c = status.concepts(cfg)
    assert c["summaries_due"] == 32 and c["summaries_refused"] == 3
    assert (c["null_equations"], c["equations_stored"], c["equations_no_page_or_pdf"]) == (330, 300, 22)
    text = _text(cfg, ["concepts"])
    assert "32 summaries due (not counting 3 refused hubs)" in text
    assert "8 equations due (330 left empty by extraction: 300 with a stored answer, 22 without a page or PDF)" \
        in text


def test_a_schedule_installed_at_another_time_says_so(cfg: Config, tmp_path: Path,
                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "home")
    agents = tmp_path / "home" / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    (agents / "com.zotwise.weekly.plist").write_text("<plist/>")
    monkeypatch.setattr(status, "installed_when", lambda _p: "Tuesday 19:00")
    text = _text(cfg, ["schedules"])
    line = next(x for x in text.splitlines() if x.startswith("schedule weekly:"))
    assert "installed for Tuesday 19:00, config says Tuesday 18:30" in line and "scripts/weekly_run.sh" in line
