"""`alerts sample-score`: shares, weights and the gate on
hand-made labelled files; with --rule, re-scored from a small store opened read-only."""

import io
from argparse import Namespace

import pytest

from zotwise.config import Config
from zotwise.discovery.alerts import command as alerts_cmd
from zotwise.discovery.alerts.score import LabelError, read_labelled, score_files, wilson
from zotwise.discovery.command import _parse

OLD = ("msg_uid", "idx", "stratum", "ratio", "coverage", "shorter_tokens", "surname_agrees", "year_agrees",
       "decision_now", "alert_title", "crossref_title", "alert_authors_venue", "alert_year", "crossref_first_author",
       "crossref_year", "doi", "label")
NEW = ("msg_uid", "idx", "stratum", "decision_now", "decision_rule2", "coverage_rule2", "reject_reason_rule2",
       "stratum_size", "alert_title", "label")


def _write(path, columns, rows):
    lines = ["\t".join(columns)] + ["\t".join(str(r.get(c, "")) for c in columns) for r in rows]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _rows(stratum, size, n, label, now, two, start=0):
    return [{"msg_uid": f"{stratum}-{start + i}", "idx": 0, "stratum": stratum, "stratum_size": size,
             "decision_now": now, "decision_rule2": two, "alert_title": "A synthetic title", "label": label}
            for i in range(n)]


def _sample(tmp_path, name="s2.tsv"):
    """flip: 10 rows of 100 (weight 10): 8 wrong rejected, 2 correct rejected by rule 2.
    above: 10 rows of 1000 (weight 100): 1 wrong rejected, 9 correct kept."""
    rows = (_rows("flip", 100, 8, "wrong", "accept", "reject")
            + _rows("flip", 100, 2, "same_work", "accept", "reject", 8)
            + _rows("above", 1000, 1, "wrong", "accept", "reject")
            + _rows("above", 1000, 9, "correct", "accept", "accept", 1))
    return _write(tmp_path / name, NEW, rows)


def test_known_counts_give_the_expected_shares_weights_and_gate(tmp_path):
    lines = score_files([_sample(tmp_path)])
    text = "\n".join(lines)
    assert lines[0] == "s2.tsv: 20 rows, correct 11 (same_work counted as correct), wrong 9"
    # Plain: all 9 wrong rejected; 2 of 11 correct rejected.
    assert "rule 2 (decision_rule2): wrong rejected 9/9 (1.00" in text
    assert "correct rejected 2/11 (0.182" in text
    # Weighted: correct rejected (2 x 10) / (2 x 10 + 9 x 100) = 20 / 920.
    assert f"correct rejected 2/11 ({20 / 920:.3f}" in text
    assert "    flip (10 rows): wrong rejected 8/8 (1.00" in text
    assert "as written (decision_now): wrong rejected 0/9 (0.00" in text
    assert lines[-1] == "  gate (rule 2): wrong rejected 1.00 >= 0.90 and correct rejected 0.022 <= 0.03: PASS"


def test_the_gate_fails_on_the_weighted_share(tmp_path):
    rows = (_rows("flip", 100, 9, "wrong", "accept", "reject")
            + _rows("above", 1000, 1, "wrong", "accept", "accept")       # weight 1000: a big miss
            + _rows("above", 1000, 0, "correct", "accept", "accept", 1)
            + _rows("flip", 100, 1, "correct", "accept", "accept", 9))
    lines = score_files([_write(tmp_path / "f.tsv", NEW, rows)])
    assert lines[-1].endswith(": FAIL") and "wrong rejected 0.08 >= 0.90" in lines[-1]


def test_an_unknown_or_empty_label_stops_the_command_and_names_the_rows(tmp_path):
    rows = _rows("flip", 10, 2, "wrong", "accept", "reject")
    rows[0]["label"], rows[1]["label"] = "maybe", ""
    path = _write(tmp_path / "bad.tsv", NEW, rows)
    with pytest.raises(LabelError, match=r"line 2 \(flip-0 #0\): maybe; line 3 \(flip-1 #0\): empty"):
        read_labelled(path)
    out = io.StringIO()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    assert alerts_cmd.alerts_command(cfg, Namespace(what="sample-score", files=[str(path)]), out) == 2
    assert "line 2" in out.getvalue()


def test_the_first_samples_format_is_read_with_plain_shares_only(tmp_path):
    rows = [dict(r, stratum="boundary") for r in _rows("b", "", 3, "correct", "accept", "")]
    rows += [dict(r, stratum="above") for r in _rows("a", "", 1, "wrong", "accept", "")]
    path = _write(tmp_path / "match_sample_1_labelled.tsv", OLD, rows)
    lines = score_files([path])
    text = "\n".join(lines)
    assert "no stratum_size column: plain shares only (weighting needs it)" in text
    assert "as written (decision_now): wrong rejected 0/1 (0.00" in text
    assert "weighted" not in text and "no store to re-score from and no decision_rule2 column: no gate" in text


def test_several_files_are_scored_each_then_together(tmp_path):
    lines = score_files([_sample(tmp_path, "a.tsv"), _sample(tmp_path, "b.tsv")])
    assert sum(1 for x in lines if "gate (rule 2)" in x) == 3
    together = lines[lines.index(next(x for x in lines if x.startswith("all 2 files together"))):]
    assert together[0].startswith("all 2 files together: 40 rows")
    assert together[-1].endswith("correct rejected 0.022 <= 0.03: PASS")


def test_wilson_interval():
    low, high = wilson(0.5, 100)
    assert 0.40 < low < 0.41 and 0.59 < high < 0.60
    assert wilson(1.0, 9)[1] == 1.0


def test_the_cli_takes_files_only_for_sample_score():
    args = _parse(["alerts", "sample-score", "a.tsv", "b.tsv"])
    assert args.files == ["a.tsv", "b.tsv"]
    with pytest.raises(SystemExit):
        _parse(["alerts", "status", "a.tsv"])


# Re-scored under the title rule from the store, read-only.

CHAPTER = "Untangling the complexity of binding across biomolecular interfaces in protein chromatography resins"
PIECE = "Untangling the complexity of binding across biomolecular"
PAPER = "Mass transfer in multimodal resins under overloaded conditions"
STORED = [  # (alert title, Crossref title, label): coverage off / the title rule reject?
    (PAPER, PAPER, "correct"),                                              # no / no
    (PIECE, CHAPTER, "correct"),                                            # no / no (fragment)
    (PAPER, "Correction to: " + PAPER, "wrong"),                            # yes / yes (notice)
    ("Hybrid benchmarking of quantum algorithms",                           # no / yes (coverage)
     "Benchmarking hybrid quantum-classical algorithms for power grid optimization problems", "wrong"),
]


def _store(tmp_path):
    from zotwise.discovery.alerts.match import candidate_json
    from zotwise.discovery.store import Candidate, open_store, store_path
    conn = open_store(store_path(tmp_path))
    for i, (alert_title, title, _) in enumerate(STORED):
        cand = Candidate(title=title, doi=f"10.1/{i}", year=2021, authors=({"family": "Holloway", "given": "B"},),
                         work_type="journal-article")
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, "
                     "match_score, doi, record) VALUES ('t-1-0', ?, '2026-11-20', ?, 'B Holloway - 2021', "
                     "'crossref', 1.0, ?, ?)", (i, alert_title, cand.doi, candidate_json(cand)))
    conn.commit()
    conn.close()
    return store_path(tmp_path)


def _labelled(tmp_path, extra=()):
    rows = [{"msg_uid": "t-1-0", "idx": i, "stratum": "above", "stratum_size": 40, "decision_now": "accept",
             "decision_rule2": "accept", "alert_title": a, "label": label}
            for i, (a, _, label) in enumerate(STORED)]
    return _write(tmp_path / "s.tsv", NEW, rows + list(extra))


@pytest.mark.parametrize("rule,expected", [((0.92, 0.0), [False, False, True, False]),
                                           ((0.92, 0.75), [False, False, True, True])])
def test_rescoring_from_the_store_gives_the_rules_decisions(tmp_path, rule, expected):
    import sqlite3
    from zotwise.discovery.alerts.score import rescore
    from zotwise.discovery.alerts.match import TitleRule
    path = _store(tmp_path)
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    rows, skipped = rescore(read_labelled(_labelled(tmp_path)), conn, TitleRule(*rule))
    conn.close()
    assert skipped == 0 and [r.rescored_rejects for r in rows] == expected


def test_sample_score_skips_a_missing_listing_and_leaves_the_store_unchanged(tmp_path):
    store = _store(tmp_path)
    before = store.read_bytes()
    gone = {"msg_uid": "t-9-0", "idx": 0, "stratum": "above", "stratum_size": 40, "decision_now": "accept",
            "decision_rule2": "accept", "alert_title": "Gone", "label": "wrong"}
    path = _labelled(tmp_path, [gone])
    out = io.StringIO()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    assert alerts_cmd.alerts_command(cfg, Namespace(what="sample-score", files=[str(path)]), out) == 0
    text = out.getvalue()
    assert "s.tsv: 4 rows" in text
    assert "skipped 1 rows: listing or record no longer stored" in text
    assert "the title rule (re-scored from the store): wrong rejected 2/2 (1.00" in text
    assert "correct rejected 0/2 (0.000" in text
    assert "gate (the title rule): wrong rejected 1.00 >= 0.90 and correct rejected 0.000 <= 0.03: PASS" in text
    assert store.read_bytes() == before


def test_sample_score_without_a_store_scores_the_files_own_decisions(tmp_path):
    path = _labelled(tmp_path)
    out = io.StringIO()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    assert alerts_cmd.alerts_command(cfg, Namespace(what="sample-score", files=[str(path)]), out) == 0
    assert "no discovery store yet, so the files' own decisions only" in out.getvalue()
    assert "gate (rule 2)" in out.getvalue()
    assert not (tmp_path / "discovery").exists() or not any((tmp_path / "discovery").iterdir())


def test_the_combined_line_weights_each_file_by_its_own_strata(tmp_path):
    # File a: flip 10 rows of 100 (weight 10), all correct, 1 rejected. File b: flip 10 rows of 1000 (weight
    # 100), all correct, none rejected. Combined: (1 x 10) / (10 x 10 + 10 x 100) = 10 / 1100.
    a = _rows("flip", 100, 1, "correct", "accept", "reject") + _rows("flip", 100, 9, "correct", "accept", "accept", 1)
    b = _rows("flip", 1000, 10, "correct", "accept", "accept", 20)
    lines = score_files([_write(tmp_path / "a.tsv", NEW, a), _write(tmp_path / "b.tsv", NEW, b)])
    together = "\n".join(lines[lines.index(next(x for x in lines if x.startswith("all 2 files together"))):])
    assert f"weighted: wrong rejected 0/0 (n/a), correct rejected 1/20 ({10 / 1100:.3f}" in together


def test_a_file_without_stratum_size_weighs_1_a_row_in_the_combined_line(tmp_path):
    old = [dict(r, stratum="boundary") for r in _rows("b", "", 2, "correct", "accept", "", 50)]
    old[0]["decision_now"] = "reject"
    lines = score_files([_write(tmp_path / "old.tsv", OLD, old), _sample(tmp_path)])
    together = "\n".join(lines[lines.index(next(x for x in lines if x.startswith("all 2 files together"))):])
    assert "rows of a file without stratum_size weigh 1 each" in together
    # as written (decision_now), correct: 1 of the old file's 2 (weight 1 each) against 11 at weights 10 and 100.
    assert f"correct rejected 1/13 ({1 / (2 + 2 * 10 + 9 * 100):.3f}" in together


def test_sample_score_parses_files_and_has_no_rule_option():
    args = _parse(["alerts", "sample-score", "a.tsv", "b.tsv"])
    assert args.files == ["a.tsv", "b.tsv"] and not hasattr(args, "rule")


def test_two_samples_with_one_name_in_two_folders_keep_their_own_weights(tmp_path):
    from zotwise.discovery.alerts.score import _weights
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    small = _write(tmp_path / "a" / "s.tsv", NEW, _rows("flip", 100, 10, "wrong", "accept", "reject"))
    big = _write(tmp_path / "b" / "s.tsv", NEW, _rows("flip", 1000, 10, "wrong", "accept", "reject"))
    rows = read_labelled(small) + read_labelled(big)
    weights = _weights(rows)
    assert sorted(weights.values()) == [10.0, 100.0]
