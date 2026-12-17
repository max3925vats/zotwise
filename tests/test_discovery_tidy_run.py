"""The tidy at the end of a real `discovery run`: after the note, still under the run's locks; a tidy that fails
is one line and never changes the run's exit; a collect-only run and a run stopped before its note never tidy."""

import argparse
import contextlib
import io
import json

from zotwise.discovery import command
from zotwise.discovery import tidy as tidy_mod
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.sunday_usage import SundayTriage

from discovery_fakes import FakeWeb
from test_discovery_run import BUDGET, _crossref, _openalex, _setup
from test_discovery_run import _no_waiting  # noqa: F401

RUN_ID = "20261217T060000Z-discovery-run"


def _run(tmp_path, monkeypatch, collect_only=False, triage=SundayTriage(0)):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    monkeypatch.setattr(command, "sunday_triage", lambda *a, **k: triage)
    args = argparse.Namespace(plan=False, collect_only=collect_only, feeds="journal", since=None, scheduled=False,
                              run_id=RUN_ID)
    items = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command._run(cfg, items, args, out)
    conn = open_store(store_path(cfg.data_dir))
    row = conn.execute("SELECT counts FROM runs WHERE run_id = ?", (RUN_ID,)).fetchone()
    conn.close()
    return code, out.getvalue() + err.getvalue(), json.loads(row[0]) if row and row[0] else {}


def test_a_real_run_ends_with_the_tidy_after_its_note(tmp_path, monkeypatch):
    code, text, counts = _run(tmp_path, monkeypatch)
    assert code == 0
    lines = text.splitlines()
    note = next(i for i, line in enumerate(lines) if line.startswith("Note: "))
    tidied = [i for i, line in enumerate(lines) if line.startswith("Tidy: ")]
    assert len(tidied) == 1 and tidied[0] > note
    assert "retired scores" in lines[tidied[0]] and "seen records" in lines[tidied[0]]
    assert set(counts["tidy"]) >= {"Retired scores", "Match records", "Raw alerts", "Seen records", "free_bytes"}


def test_a_failed_tidy_is_one_line_and_leaves_the_runs_exit_alone(tmp_path, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk went away")
    monkeypatch.setattr(tidy_mod, "tidy", broken)
    code, text, counts = _run(tmp_path, monkeypatch)
    assert code == 0
    said = [line for line in text.splitlines() if "Tidy" in line]
    assert said == ["Tidy: not finished (OSError: disk went away); the run is not affected, the next run tries again"]
    assert counts["tidy"] == {"error": "OSError: disk went away"} and "note" in counts


def test_collect_only_and_a_run_stopped_before_its_note_never_tidy(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(tidy_mod, "tidy", lambda *a, **k: calls.append(a))
    _run(tmp_path / "collect", monkeypatch, collect_only=True)
    _run(tmp_path / "stopped", monkeypatch, triage=SundayTriage(3, "usage cap: 5-hour 91% over 90%", hand_stop=True))
    assert calls == []
