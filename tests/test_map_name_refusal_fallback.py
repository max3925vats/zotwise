"""The naming step's refusal fallback with two listed models, fake sessions only: each is tried in order while the one
before refused, and the first that is not refused ends it."""

import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from map_fakes import make_db
from zotwise.conceptmap import run as map_run
from zotwise.conceptmap.grouping import group_hubs
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.place import fold_in
from zotwise.consolidate.session import FAILED, REFUSED, SessionResult

MAIN, FIRST, LAST = ("claude-opus-5-6", "high"), ("claude-opus-5-5", "high"), ("claude-opus-5", "high")


@pytest.mark.parametrize("refusing, went", [
    ((), [MAIN]),
    ((MAIN,), [MAIN, FIRST]),
    ((MAIN, FIRST), [MAIN, FIRST, LAST]),
    ((MAIN, FIRST, LAST), [MAIN, FIRST, LAST]),
])
def test_naming_goes_down_the_list_only_while_refused(tmp_path, monkeypatch, refusing, went):
    inputs = read_inputs(make_db(tmp_path / "corpus.sqlite"), 3)
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    cfg = SimpleNamespace(data_dir=tmp_path / "data")
    cfg.data_dir.mkdir()
    calls = []

    def session(cfg, cmap, inputs, groups, unplaced, run_id, opts, extractor, skill_dir):
        calls.append((opts.model, opts.effort))
        # An answer that does not check out ends the walk as an ok one does: only a refusal goes on.
        return SessionResult(REFUSED if calls[-1] in refusing else FAILED, "test")

    monkeypatch.setattr(map_run, "_session", session)
    monkeypatch.setattr(map_run, "skill_tag", lambda _d: "0.1.0")
    monkeypatch.setattr(map_run, "skill_hash", lambda _d: "0" * 16)
    opts = map_run.NameOptions(*MAIN, fallback=(FIRST, LAST))
    map_run.name_groups(cfg, cmap, inputs, cmap.groups, io.StringIO(), opts, None, Path("skill"))
    assert calls == went
