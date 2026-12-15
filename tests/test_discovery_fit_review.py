"""Edge cases of the learned fit: pruning overflow, manual fits never replacing run fits, a rerun
in the same week not making a streak, triage following the version the run used, a learned-step failure
falling back to cold."""

from datetime import datetime, timedelta, timezone

import numpy as np

from zotwise.discovery import pruning
from zotwise.discovery.bars import Bar, _insert, active_model
from zotwise.discovery.fit import decide as d
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.fit import weekly
from zotwise.discovery.fit.week import Week
from zotwise.discovery.store import open_store, store_path

from fit_fakes import synthetic
from test_discovery_fit_decide import _labels
from test_discovery_prefilter import _cfg

SUNDAY = datetime(2026, 12, 27, 6, tzinfo=timezone.utc)
COLD_V = "cold-2026-11-22-0123456789ab"


def test_tail_above_does_not_overflow_on_large_counts():
    assert pruning.tail_above(150, 10000) > 0.99           # a 1.5 percent yield: well above 1 percent
    assert pruning.tail_above(50, 10000) < 1e-6            # a 0.5 percent yield: well below
    assert pruning.tail_above(300, 50000) < 1e-6
    assert abs(pruning.tail_above(3, 200) - 0.857) < 0.01


def _env(tmp_path, monkeypatch, week_id="run-x"):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _labels(conn, 120, 120, 0)
    base = Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat())
    _insert(conn, base)
    weeks = {"id": week_id}
    rng = np.random.default_rng(3)
    X = rng.normal(size=(50, len(FEATURES)))
    monkeypatch.setattr(d, "build_training", lambda *a, **k: synthetic())
    monkeypatch.setattr(d, "last_week", lambda *a, **k: Week(weeks["id"], list(range(50)), X, 20))
    monkeypatch.setattr(d, "qualify", lambda *a: (True, None))
    return cfg, conn, base, weeks


def test_a_manual_fit_never_replaces_a_run_fit(tmp_path, monkeypatch):
    cfg, conn, base, weeks = _env(tmp_path, monkeypatch)
    d.fit_and_decide(cfg, conn, [], None, SUNDAY, None, base, d.RUN, "r1")
    weeks["id"] = "run-y"
    run2 = d.fit_and_decide(cfg, conn, [], None, SUNDAY + timedelta(days=7), None, base, d.RUN, "r2")
    assert run2.active
    # Any client means enrichment ran: a manual fit with it, at or above the run line, is stored.
    manual = d.fit_and_decide(cfg, conn, [], object(), SUNDAY + timedelta(days=7, hours=2), None, base, d.MANUAL)
    assert manual.fit_id != run2.fit_id
    assert active_model(conn, cfg).model_version == run2.fit_id
    kinds = {r[0]: r[1] for r in conn.execute("SELECT fit_id, kind FROM fits")}
    assert kinds[run2.fit_id] == "run" and kinds[manual.fit_id] == "manual"


def test_a_rerun_in_the_same_week_does_not_make_a_streak(tmp_path, monkeypatch):
    cfg, conn, base, weeks = _env(tmp_path, monkeypatch)
    first = d.fit_and_decide(cfg, conn, [], None, SUNDAY, None, base, d.RUN, "r1")
    rerun = d.fit_and_decide(cfg, conn, [], None, SUNDAY + timedelta(days=1), None, base, d.RUN, "r1b")
    assert not first.active and not rerun.active
    weeks["id"] = "run-y"
    nxt = d.fit_and_decide(cfg, conn, [], None, SUNDAY + timedelta(days=7), None, base, d.RUN, "r2")
    assert nxt.active


def test_a_learned_step_failure_falls_back_to_cold(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    base = Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat())

    def boom(*a, **k):
        raise ValueError("bad stored model")

    monkeypatch.setattr(weekly, "fit_and_decide", boom)
    step = weekly.safe_learned_step(cfg, conn, [], None, SUNDAY, None, base, frozenset(), "r1")
    assert step.version == COLD_V and step.line.startswith("Score in use: cold")
    assert "learned step failed: bad stored model" in step.notes[0]


def test_triage_follows_the_version_the_run_used(tmp_path):
    from zotwise.discovery.bars import insert_learned
    from zotwise.discovery.triage.context import load_context
    from triage_fakes import skill, write_hubs
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    base = Bar(COLD_V, 0.4, 0.3, 6, 6, SUNDAY.isoformat())
    _insert(conn, base)
    insert_learned(conn, "learned-x", 0.5, base, SUNDAY)
    conn.execute("INSERT INTO fits (fit_id, kind, fitted_at, model_kind, active_from) VALUES "
                 "('learned-x', 'run', 't', 'logistic', 't')")
    conn.commit()
    write_hubs(cfg)
    folder = skill(tmp_path)
    assert load_context(cfg, conn, [], folder, learned=True).bar.model_version == "learned-x"
    assert load_context(cfg, conn, [], folder, learned=True, version=COLD_V).bar.model_version == COLD_V
