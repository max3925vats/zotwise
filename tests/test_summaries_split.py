"""Split and retry, opt-in with `--split-refused`.
A refused batch is retried in halves on the same model until only concepts refused on their own are marked.
Fake sessions only: a trigger concept refuses every batch it is in. No test runs claude."""

import contextlib
import io
import json
from pathlib import Path
from typing import List, Optional, Sequence, Set

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.summaries import inputs as inputs_mod
from zotwise.summaries import split as split_mod
from zotwise.summaries.command import summaries_main
from zotwise.summaries.run import EXIT_LIMIT, EXIT_OK, EXIT_STOP, SummaryOptions, run_summaries
from zotwise.summaries.split import halves, split_refused
from zotwise.summaries.store import read_current, read_refused

from summaries_fakes import FakeSummarize, library


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    # One batch of 6: the library's first six due concepts.
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 6)
    return library(tmp_path)


class Triggers:
    """Refuses any session holding a concept at these positions of the first session's list (the batch's run
    order), so a test names its triggers without knowing the fixture's concept names."""

    def __init__(self, positions: Sequence[int]):
        self.positions = positions
        self.names: Optional[Set[str]] = None
        self.sessions: List[List[str]] = []

    def __call__(self, names: List[str]) -> bool:
        if self.names is None:
            self.names = {names[p] for p in self.positions}
        self.sessions.append(names)
        return bool(self.names & set(names))


def _run(cfg, skill, fake, **opts):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_summaries(cfg, SummaryOptions(limit=6, **opts), extractor=fake, out=out, skill_dir=skill,
                             verbose=True)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _marked(cfg) -> List[str]:
    return sorted(m.canonical for m in read_refused(cfg.summaries_path))


def _logged(cfg) -> dict:
    return json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])


def test_without_the_flag_a_refused_batch_marks_every_concept_and_runs_no_extra_session(env):
    cfg, z, skill = env
    trigger = Triggers([3])
    code, text = _run(cfg, skill, FakeSummarize(refuse_if=trigger, data_dir=cfg.data_dir))
    assert code == EXIT_OK and len(trigger.sessions) == 1
    assert _marked(cfg) == sorted(trigger.sessions[0]) and read_current(cfg.summaries_path).keys() == []
    logged = _logged(cfg)
    assert logged["split"] == [] and logged["batches"] == 1 and logged["batches_ok"] == 0
    assert len(logged["refused"]) == 1 and "split          batch" not in text


def test_the_flag_reaches_the_run_from_the_command_line(monkeypatch):
    seen = {}
    monkeypatch.setattr("zotwise.summaries.command.load_config", lambda: "cfg")

    def fake_run(cfg, opts, out=None):
        seen["opts"] = opts
        return 0
    monkeypatch.setattr("zotwise.summaries.command.run_summaries", fake_run)
    assert summaries_main(["--split-refused", "--limit", "5"], out=io.StringIO()) == 0
    assert seen["opts"].split_refused is True
    seen.clear()
    summaries_main(["--limit", "5"], out=io.StringIO())
    assert seen["opts"].split_refused is False


def test_split_isolates_one_trigger_and_stores_the_bystanders(env):
    cfg, z, skill = env
    trigger = Triggers([3])
    fake = FakeSummarize(refuse_if=trigger, data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake, split_refused=True)
    batch = trigger.sessions[0]
    # 6 refused; [0 1 2] ok; [3 4 5] refused; [3 4] refused; [3] refused, marked; [4] ok; [5] ok.
    assert [len(s) for s in trigger.sessions] == [6, 3, 3, 2, 1, 1, 1]
    assert code == EXIT_OK and _marked(cfg) == [batch[3]]
    assert len(read_current(cfg.summaries_path).keys()) == 5
    logged = _logged(cfg)
    assert logged["split"] == [{"batch": 1, "concepts": 6, "sessions": 6, "isolated": [batch[3]], "stopped": False}]
    # The fields auto_usage.py reads keep their meaning: the batch was refused, not ok; its pieces' concepts
    # count as stored ok.
    assert logged["batches"] == 1 and logged["batches_ok"] == 0 and len(logged["refused"]) == 1
    assert logged["concepts_ok"] == 5
    assert "split          batch 1/1  6 concepts: 6 sessions, 1 isolated" in text
    assert f"Refused batches split: 1\n  batch 1 (6 concepts): 6 sessions, isolated 1: {batch[3]}" in text
    assert "refused        batch 1.2.1.1  1 concepts" in text and "ok             batch 1.1  3 concepts" in text


def test_split_isolates_two_triggers(env):
    cfg, z, skill = env
    trigger = Triggers([0, 5])
    code, text = _run(cfg, skill, FakeSummarize(refuse_if=trigger, data_dir=cfg.data_dir), split_refused=True)
    batch = trigger.sessions[0]
    # 6; [0 1 2] refused; [0 1] refused; [0]; [1] ok; [2] ok; [3 4 5] refused; [3 4] ok; [5].
    assert [len(s) for s in trigger.sessions] == [6, 3, 2, 1, 1, 1, 3, 2, 1]
    assert code == EXIT_OK and _marked(cfg) == sorted([batch[0], batch[5]])
    assert len(read_current(cfg.summaries_path).keys()) == 4
    assert _logged(cfg)["split"][0] == {"batch": 1, "concepts": 6, "sessions": 8, "isolated": [batch[0], batch[5]],
                                        "stopped": False}


def test_the_depth_cap_marks_every_concept_of_the_last_piece(env, monkeypatch):
    cfg, z, skill = env
    monkeypatch.setattr(split_mod, "MAX_LEVELS", 2)
    trigger = Triggers([3])
    code, text = _run(cfg, skill, FakeSummarize(refuse_if=trigger, data_dir=cfg.data_dir), split_refused=True)
    batch = trigger.sessions[0]
    # 6; [0 1 2] ok; [3 4 5] refused (level 1); [3 4] refused at level 2: both marked; [5] ok.
    assert [len(s) for s in trigger.sessions] == [6, 3, 3, 2, 1]
    assert code == EXIT_OK and _marked(cfg) == sorted([batch[3], batch[4]])
    assert _logged(cfg)["split"][0]["isolated"] == [batch[3], batch[4]]


def test_the_real_cap_is_four_levels_below_the_batch():
    # 20 concepts, trigger first: 10, 5, 3, then a piece of 2 at level 4 is marked whole.
    marked: List[List[int]] = []
    ran: List[List[int]] = []

    def run_piece(piece, label):
        ran.append(list(piece))
        return split_mod.REFUSED if 0 in piece else split_mod.OK
    done = split_refused(list(range(20)), run_piece, lambda piece: marked.append(list(piece)), "1")
    assert split_mod.MAX_LEVELS == 4 and marked == [[0, 1]] and done.isolated == [0, 1]
    assert [len(p) for p in ran] == [10, 5, 3, 2, 1, 2, 5, 10] and done.sessions == 8 and not done.stopped
    assert halves([1, 2, 3]) == ([1, 2], [3]) and halves([1]) == ([1], [])


def test_a_usage_limit_mid_split_stops_and_leaves_the_rest_due_and_unmarked(env):
    cfg, z, skill = env
    fake = FakeSummarize(modes=["refused", "ok", "limit"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake, split_refused=True)
    assert code == EXIT_LIMIT and len(fake.calls) == 3 and _marked(cfg) == []
    assert len(read_current(cfg.summaries_path).keys()) == 3
    assert "Stopped: usage or rate limit at batch 1.2" in text
    logged = _logged(cfg)
    assert logged["split"][0]["stopped"] is True and logged["split"][0]["sessions"] == 2
    # The unrun half is still due, and a plain run would take it (nothing marked).
    code, text = _run(cfg, skill, FakeSummarize(data_dir=cfg.data_dir), dry_run=True)
    assert "Skipped, refused" not in text


def test_a_failed_piece_counts_toward_the_consecutive_failures_stop(env):
    cfg, z, skill = env
    fake = FakeSummarize(modes=["refused", "failed_reply", "refused", "failed_reply", "failed_reply"],
                         data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake, split_refused=True)
    # [0 1 2] failed; [3 4 5] refused; [3 4] failed; [5] failed: three in a row stop the run.
    assert code == EXIT_STOP and len(fake.calls) == 5 and "3 consecutive failed batches" in text
    assert _marked(cfg) == [] and len(_logged(cfg)["failed"]) == 3


@pytest.mark.parametrize("workers", [1, 3])
def test_split_halves_join_the_worker_pool_with_the_same_result(env, workers):
    # With several sessions at once the halves are queued as new items; what is stored and marked is the
    # same as one at a time (workers 1 with a threshold goes through the pool too).
    cfg, z, skill = env
    trigger = Triggers([1, 4])
    fake = FakeSummarize(refuse_if=trigger, data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake, split_refused=True, workers=workers, weekly_max=100)
    batch = trigger.sessions[0]
    assert code == EXIT_OK and _marked(cfg) == sorted([batch[1], batch[4]])
    assert len(read_current(cfg.summaries_path).keys()) == 4
    logged = _logged(cfg)
    assert logged["split"][0]["isolated"] == [batch[1], batch[4]] and logged["concepts_ok"] == 4
    assert "split          batch 1/1  6 concepts" in text
