"""Alert title matching: RapidFuzz token set ratio plus a coverage
guard, both cut-offs from config; `alerts match-sample`. Local only."""

import csv
import dataclasses
import io
from argparse import Namespace

from zotwise.config import Config
from zotwise.discovery.alerts import command as alerts_cmd
from zotwise.discovery.alerts.match import TitleRule, candidate_json, coverage, crossref_accepts, token_set_ratio
from zotwise.discovery.alerts.sample import draw_sample, write_sample
from zotwise.discovery.store import Candidate, open_store, store_path

GUARD = TitleRule(0.92, 0.8)
RATIO_ONLY = TitleRule(0.92, 0.0)       # the coverage guard off by override: the ratio and one agreement
QUANTUM = ("Hybrid benchmarking of quantum algorithms",
           "Benchmarking hybrid quantum-classical algorithms for power grid optimization problems")
QUBITS = ("Superconducting qubits: challenges and innovations toward universal quantum ...", "Superconducting Qubits")


def _cand(title, family="Holloway", year=2021, doi="10.1/x"):
    return Candidate(title=title, doi=doi, year=year, authors=({"family": family, "given": "B"},))


def test_the_review_wrong_matches_pass_the_ratio_alone_and_fail_on_coverage():
    for alert_title, crossref_title in (QUANTUM, QUBITS):
        cand = _cand(crossref_title)
        assert token_set_ratio(alert_title, crossref_title) >= 0.92
        assert crossref_accepts(alert_title, "Holloway", 2021, cand, RATIO_ONLY)[0]
        assert not crossref_accepts(alert_title, "Holloway", 2021, cand)[0]           # the title rule
        assert not crossref_accepts(alert_title, "Holloway", 2021, cand, GUARD)[0]


def test_true_matches_with_a_short_subtitle_dropped_are_kept():
    for full, short in (
            ("Single-pass tangential flow filtration for concentration of monoclonal antibodies: a review",
             "Single-pass tangential flow filtration for concentration of monoclonal antibodies"),
            ("Continuous capture of monoclonal antibodies by multi-column chromatography: process design",
             "Continuous capture of monoclonal antibodies by multi-column chromatography")):
        assert coverage(full, short)[0] >= 0.8
        assert crossref_accepts(full, "Holloway", None, _cand(short), GUARD)[0]
        assert crossref_accepts(short, "Nobody", 2021, _cand(full), GUARD)[0]


def test_a_short_title_needs_both_surname_and_year_with_the_guard_on():
    title = "Protein A resins"
    assert coverage(title, title) == (1.0, 3)
    assert crossref_accepts(title, "Holloway", 2021, _cand(title), GUARD)[0]
    assert not crossref_accepts(title, "Holloway", 2019, _cand(title), GUARD)[0]
    assert not crossref_accepts(title, "Nobody", 2021, _cand(title), GUARD)[0]
    # Guard off: either agreement is enough.
    assert crossref_accepts(title, "Nobody", 2021, _cand(title), RATIO_ONLY)[0]


def test_the_cutoffs_come_from_config_with_the_title_rule_as_default(tmp_path):
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    assert TitleRule.from_config(cfg) == TitleRule(0.92, 0.75)
    cfg = dataclasses.replace(cfg, alert_title_min_ratio=0.9, alert_title_min_coverage=0.75)
    assert TitleRule.from_config(cfg) == TitleRule(0.9, 0.75)


def _stored(tmp_path, pairs):
    """Stored Crossref matches: (alert title, alert author line, crossref title, cand_id)."""
    conn = open_store(store_path(tmp_path))
    for i, (alert_title, line, crossref_title, cand_id) in enumerate(pairs):
        cand = _cand(crossref_title, doi=f"10.1/{i}")
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, "
                     "match_score, doi, record, cand_id) VALUES (?, ?, '2026-11-20', ?, ?, 'crossref', 1.0, ?, ?, ?)",
                     ("t-1-0", i, alert_title, line, cand.doi, candidate_json(cand), cand_id))
    conn.commit()
    return conn


def _pairs():
    return [(*QUANTUM[:1], "B Holloway - 2021", QUANTUM[1], None),
            (QUBITS[0], "B Holloway - 2021", QUBITS[1], 7),
            ("Membrane adsorbers for virus clearance", "B Holloway - 2021", "Membrane adsorbers for virus clearance",
             None)]


def test_match_sample_is_stratified_one_row_per_title_and_leaves_the_store_alone(tmp_path):
    pairs = _pairs() + [(QUANTUM[0], "B Holloway - 2021", QUANTUM[1], None)]        # the same title again
    conn = _stored(tmp_path, pairs)
    before = conn.execute("SELECT * FROM alert_listings ORDER BY idx").fetchall()
    # Both wrong matches flip under the title rule.
    drawn = draw_sample(conn, TitleRule(), 100)
    assert sorted(d.stratum for d in drawn) == ["above", "flip", "flip"]
    path, counts = write_sample(conn, TitleRule(), 100, tmp_path)
    assert counts == {"flip": 2, "boundary": 0, "above": 1}
    rows = list(csv.DictReader(path.open(encoding="utf-8"), delimiter="\t"))
    flips = [r for r in rows if r["stratum"] == "flip"]
    assert {r["decision_now"] for r in flips} == {"reject"} and {r["reject_reason"] for r in flips} == {"coverage"}
    assert all(r["label"] == "" for r in rows) and rows[0]["alert_title"] and rows[0]["crossref_title"]
    assert list(rows[0])[-1] == "label"
    assert [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")] == [tuple(r) for r in before]
    assert [d.stratum for d in draw_sample(conn, TitleRule(), 2)] == ["flip", "above"]


def test_the_commands_run_on_the_store(tmp_path, monkeypatch):
    _stored(tmp_path, _pairs()).close()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path, alert_title_min_coverage=0.8)
    out = io.StringIO()
    args = Namespace(what="match-sample", n=100, apply=False)
    assert alerts_cmd.alerts_command(cfg, args, out) == 0
    assert "3 stored Crossref matches (flip 2, boundary 0, above 1; seed 56)" in out.getvalue()
