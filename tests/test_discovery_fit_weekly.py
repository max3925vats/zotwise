"""The learned score in a real weekly run."""

import json

import numpy as np
import pytest

from zotwise.discovery import note
from zotwise.discovery import prefilter as pf
from zotwise.discovery.bars import active_model, insert_learned
from zotwise.discovery.fit import weekly
from zotwise.discovery.fit.data import FEATURES
from zotwise.discovery.fit.decide import RUN, Eligibility, FitOutcome
from zotwise.discovery.store import Candidate, upsert
from zotwise.discovery.triage.context import load_context
from zotwise.discovery.triage.inputs import due_rows
from zotwise.discovery.triage.store import ensure_tables

from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store
from triage_fakes import skill, write_hubs

FIT_ID = "learned-2026-11-22-abcdef12"
TITLES = ["Protein A capture of antibodies", "Depth filters for harvest", "Ion exchange of charge variants",
          "Nanofiltration of parvovirus", "Lysozyme on charged surfaces", "Resin screening with learning"]


def _weekly_store(tmp_path):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    for i, title in enumerate(TITLES):
        upsert(conn, Candidate(title, doi=f"10.6/w{i}", abstract=f"Abstract on {title.lower()}.",
                               abstract_source="crossref", authors=({"family": "Lee"},)), "journal", "d", "r", NOW)
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    return cfg, conn, stats


def _no_fit(*a, **k):
    return FitOutcome(RUN, Eligibility(112.0, 64.5, 112, 129), 100.0, error="needs 35.5 more negative")


def _in_use(conn, cold, coef_a=-40.0):
    """A logistic fit in use whose score falls as `a` rises: the opposite order to the cold score."""
    insert_learned(conn, FIT_ID, 0.5, cold, NOW)
    coef = [coef_a if f == "a" else 0.0 for f in FEATURES]
    a = [r[0] for r in conn.execute("SELECT score FROM scores")]
    params = {"features": list(FEATURES), "mean": [0.0] * len(FEATURES), "scale": [1.0] * len(FEATURES),
              "coef": coef, "intercept": float(-coef_a * float(np.median(a))), "c": 1.0}
    conn.execute("INSERT INTO fits (fit_id, kind, base_version, fitted_at, model, model_kind, bar, oof_recall, "
                 "share_learned, share_cold, qualifies, active_from) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
                 (FIT_ID, RUN, cold.model_version, NOW.isoformat(), json.dumps(params), "logistic", 0.5, 0.96, 0.14,
                  0.22, 1, NOW.isoformat()))
    conn.commit()


def test_with_no_fit_in_use_scores_are_unchanged(tmp_path, monkeypatch):
    cfg, conn, stats = _weekly_store(tmp_path)
    before = sorted(tuple(r) for r in conn.execute("SELECT * FROM scores"))
    monkeypatch.setattr(weekly, "fit_and_decide", _no_fit)
    step = weekly.learned_step(cfg, conn, LIBRARY, None, NOW, FakeFactory(), stats.bar, stats.excluded, "run-1")
    assert step.version == stats.bar.model_version and step.scored == 0
    assert sorted(tuple(r) for r in conn.execute("SELECT * FROM scores")) == before
    assert step.line == ("Score in use: cold (learned fit: 112 positive, 64.5 negative by weight; needs 35.5 more "
                         "negative)")


def test_the_footer_is_as_before_without_learned_counts_and_gains_one_line_with_them():
    counts = {"feeds": {"journal": {"items": 3}}, "total": {"above_bar": 2}, "scored": 3, "window": ["a", "b"]}
    plain = note.footer_lines(counts, 1, 1)
    assert plain == ["## This run", "", "Found per feed: journal 3.", "Scored 3, above the bar 2, triaged 1, shown 1.",
                     "Dates covered: a to b.", ""]
    line = "Score in use: cold (learned fit: 112 positive, 64.5 negative by weight; needs 35.5 more negative)"
    got = note.footer_lines({**counts, "learned": {"line": line}}, 1, 1)
    assert got == plain[:-1] + [line + ".", ""]
    pruned = note.footer_lines({**counts, "feed_pruning": {"proposals": 2}}, 1, 1)
    assert pruned[-2] == "Feed pruning: 2 proposals (discovery feeds)."


def test_with_a_fit_in_use_both_rows_exist_and_triage_follows_the_learned_score(tmp_path, monkeypatch):
    cfg, conn, stats = _weekly_store(tmp_path)
    cold = stats.bar
    _in_use(conn, cold)
    monkeypatch.setattr(weekly, "fit_and_decide", _no_fit)
    step = weekly.learned_step(cfg, conn, LIBRARY, None, NOW, FakeFactory(), cold, stats.excluded, "run-1")
    assert step.version == FIT_ID and step.scored == len(TITLES)
    versions = {r[0]: r[1] for r in conn.execute("SELECT model_version, COUNT(*) FROM scores GROUP BY model_version")}
    assert versions == {cold.model_version: len(TITLES), FIT_ID: len(TITLES)}
    learned = {r[0]: (r[1], r[2]) for r in conn.execute("SELECT cand_id, score, above_bar FROM scores "
                                                         "WHERE model_version = ?", (FIT_ID,))}
    assert all(above == int(p >= 0.5) for p, above in learned.values())
    ensure_tables(conn)
    cold_order = [int(r["cand_id"]) for r in due_rows(conn, cold.model_version, "h", frozenset())]
    learned_order = [int(r["cand_id"]) for r in due_rows(conn, FIT_ID, "h", frozenset())]
    above = [c for c in learned if learned[c][1]]
    assert learned_order == sorted(above, key=lambda c: (-learned[c][0], c)) and 0 < len(above) < len(TITLES)
    assert learned_order[:2] != cold_order[:2]
    assert step.line == (f"Score in use: {FIT_ID} since {NOW.date().isoformat()}; recall 0.96 at its bar; last week "
                         "above the bar: learned 14 percent, cold 22 percent")
    # A second pass scores nothing again under the learned version.
    again = weekly.learned_step(cfg, conn, LIBRARY, None, NOW, FakeFactory(), cold, stats.excluded, "run-2")
    assert again.scored == 0


def test_weekly_triage_follows_the_score_in_use_and_backlog_keeps_cold(tmp_path):
    cfg, conn, stats = _weekly_store(tmp_path)
    _in_use(conn, stats.bar)
    write_hubs(cfg)
    folder = skill(tmp_path)
    assert load_context(cfg, conn, [], folder, learned=True).bar.model_version == FIT_ID
    assert load_context(cfg, conn, [], folder).bar.model_version == stats.bar.model_version


def test_backlog_and_backfill_rank_keep_the_cold_version(tmp_path):
    cfg, conn, stats = _weekly_store(tmp_path)
    _in_use(conn, stats.bar)
    assert active_model(conn, cfg).model_version == FIT_ID
    cid = upsert(conn, Candidate("Backlog paper on resins", doi="10.6/bl", abstract="Resins.",
                                 abstract_source="crossref"), "scholar_alert", "m", "backlog-1", NOW)
    got = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory(), only={cid})
    assert got.bar.model_version == stats.bar.model_version and got.scored == 1
    assert [tuple(r) for r in conn.execute("SELECT model_version FROM scores WHERE cand_id = ?", (cid,))] == \
        [(stats.bar.model_version,)]


@pytest.fixture
def no_fitting(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("fitted")
    # Every name a caller looks the fit up by: the weekly run's and `discovery fit`'s own imports.
    from zotwise.discovery.fit import command as fit_command
    monkeypatch.setattr(weekly, "fit_and_decide", boom)
    monkeypatch.setattr(fit_command, "fit_and_decide", boom)
    monkeypatch.setattr(weekly, "learned_step", boom)


def test_a_dry_run_and_discovery_score_never_fit(tmp_path, monkeypatch, no_fitting):
    from discovery_fakes import FakeWeb
    from zotwise.discovery import command
    from test_discovery_score_command import BUDGET, _crossref, _main, _openalex, _setup
    monkeypatch.setattr(command, "learned_step", weekly.learned_step)
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,topic", "--since", "2026-11-14"])
    assert code == 0, text
    assert not any(ln.startswith("Score in use") for ln in text.splitlines())
    code, text = _main(["score"])
    assert code == 0, text


def test_a_real_run_records_the_line_in_its_counts_and_note(tmp_path, monkeypatch):
    from discovery_fakes import FakeWeb
    from zotwise.discovery import command, sunday
    from test_discovery_score_command import BUDGET, LIBRARY as ITEMS, _crossref, _main, _openalex, _setup
    seen = {}

    def step(cfg, conn, items, client, now, factory, cold, skip, run_id):
        seen["run_id"] = run_id
        return weekly.LearnedStep(cold.model_version, "Score in use: cold (learned fit: 3 positive, 0 negative by "
                                                      "weight; needs 97 more positive and 100 more negative)")

    monkeypatch.setattr(command, "learned_step", step)
    monkeypatch.setattr(sunday, "refresh_inventory", lambda cfg, fetch=None: list(ITEMS))
    # Triage is not what this test is about (it has no hubs to name here): a clean triage, so the run's own exit
    # code says whether the rest of the run, the learned step and the note, went through.
    from zotwise.discovery.sunday_usage import SundayTriage
    monkeypatch.setattr(command, "sunday_triage", lambda *a, **k: SundayTriage(0))
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--feeds", "journal,topic", "--since", "2026-11-14"])
    assert code == 0, text
    assert seen["run_id"] and "Score in use: cold (learned fit: 3 positive" in text
    from zotwise.discovery.store import open_store, store_path
    conn = open_store(store_path(cfg.data_dir))
    counts = json.loads(conn.execute("SELECT counts FROM runs WHERE run_id = ?", (seen["run_id"],)).fetchone()[0])
    assert counts["learned"]["line"].startswith("Score in use: cold") and "note" in counts
    body = (cfg.vault_root / counts["note"]["file"]).read_text(encoding="utf-8")
    assert "needs 97 more positive and 100 more negative)." in body
