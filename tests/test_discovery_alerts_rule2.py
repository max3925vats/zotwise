"""The alert title rule: plain-text titles, ellipsis-cut alert titles and peer-review items; the cut-offs from
config, and the old `alert_title_rule` key warned about once. Synthetic titles only."""

import dataclasses

import pytest

from zotwise.config import Config
from zotwise.discovery.alerts.match import (PEER_REVIEW, TitleRule, coverage, crossref_accepts, is_peer_review,
                                             reject_reason)
from zotwise.discovery.alerts.matching import match_listings
from zotwise.discovery.records import title_text
from zotwise.discovery.store import Candidate, open_store, store_path
from zotwise.net import reset_hosts

from discovery_fakes import crossref_item, crossref_page

RULE = TitleRule()
FULL = "Continuous capture of monoclonal antibodies by periodic counter-current chromatography in a pilot plant"
CUT = "Continuous capture of monoclonal antibodies by periodic counter-current …"


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _cand(title, family="Holloway", year=2021, doi="10.1/x", work_type="journal-article"):
    return Candidate(title=title, doi=doi, year=year, authors=({"family": family, "given": "B"},),
                     work_type=work_type)


def test_an_escaped_tag_title_comes_out_plain():
    assert title_text("&lt;em&gt;From resin to column&lt;/em&gt;: packing studies") == \
        "From resin to column: packing studies"
    assert title_text("&amp;lt;i&amp;gt;In situ&amp;lt;/i&amp;gt; fouling") == "In situ fouling"   # escaped twice
    clean = "Viral clearance by low pH hold, p < 0.05 and AT&T"
    assert title_text(clean) == clean                      # no markup: unchanged
    assert title_text("Effect of p &lt; 0.05 cut-offs") == "Effect of p < 0.05 cut-offs"


def test_a_mathml_title_counts_as_its_text():
    mathml = ("Adsorption of <mml:math><mml:msub><mml:mi>H</mml:mi>\n <mml:mn>2</mml:mn></mml:msub>"
              "<mml:annotation encoding=\"TeX\">H_2</mml:annotation></mml:math> on resins")
    assert title_text(mathml) == "Adsorption of H2 on resins"
    assert coverage("Adsorption of H2 on resins", mathml) == (1.0, 5)
    escaped = "Adsorption of &lt;mml:math&gt;&lt;mml:mi&gt;H&lt;/mml:mi&gt;&lt;/mml:math&gt; on resins"
    assert coverage("Adsorption of H on resins", escaped) == (1.0, 5)


def test_a_truncated_alert_title_has_full_coverage():
    assert coverage(CUT, FULL) == (1.0, 9)
    assert coverage(CUT.replace("…", "..."), FULL) == (1.0, 9)
    plain = coverage(CUT, FULL, truncation=False)
    assert plain[0] < 0.75 and plain == (9 / 14, 9)                # what the ellipsis rule saves it from
    assert crossref_accepts(CUT, "Holloway", 2021, _cand(FULL), RULE)[0]


def test_peer_review_items_are_recognised():
    title = "Hydrophobic interaction chromatography of bispecific antibodies"
    assert is_peer_review(_cand(title, work_type="peer-review"))
    assert is_peer_review(_cand(title, doi="10.1039/d6sc00001a/v3/response1"))
    assert is_peer_review(_cand(title, doi="10.1039/d6sc00001a/v2/review2"))
    assert is_peer_review(_cand(title, doi="10.7554/elife.1/decision1"))
    assert is_peer_review(_cand(f"Author response for \"{title}\""))
    assert is_peer_review(_cand(f"Review for \"{title}\""))
    assert is_peer_review(_cand(f"Decision letter for \"{title}\""))
    assert not is_peer_review(_cand(title))
    assert not is_peer_review(_cand("A review of protein A ligands"))


def test_a_peer_review_record_is_rejected():
    title = "Hydrophobic interaction chromatography of bispecific antibodies"
    review = _cand(f"Author response for \"{title}\"", doi="10.1039/d6sc00001a/v3/response1")
    assert reject_reason(title, "Holloway", 2021, review, RULE)[0] == PEER_REVIEW


def test_after_a_peer_review_result_the_next_candidate_is_tried(tmp_path):
    title = "Hydrophobic interaction chromatography of bispecific antibodies"
    items = [crossref_item("10.1039/d6sc00001a/v3/response1", title=f"Author response for \"{title}\"",
                           family="Holloway", type="peer-review"),
             crossref_item("10.1039/d6sc00001a", title=title, family="Holloway")]

    class _Crossref:
        def get(self, url, params):
            return crossref_page(items, None)

    class _OpenAlex:
        def get(self, url, params):
            raise AssertionError("no URL DOI, so no OpenAlex call")

    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) "
                 "VALUES ('t-1-0', 0, '2026-11-20', ?, 'B Holloway - 2026')", (title,))
    conn.commit()
    report = match_listings(conn, _Crossref(), _OpenAlex(), rule=RULE)
    assert report.crossref == 1
    assert conn.execute("SELECT doi FROM alert_listings").fetchone()[0] == "10.1039/d6sc00001a"
    conn.close()


def test_a_subset_title_of_another_paper_is_rejected():
    alert_title = "Hybrid benchmarking of quantum algorithms"
    other = "Benchmarking hybrid quantum-classical algorithms for power grid optimization problems"
    assert not crossref_accepts(alert_title, "Holloway", 2021, _cand(other), RULE)[0]
    # The coverage guard off (an override), the ratio alone accepts it.
    assert crossref_accepts(alert_title, "Holloway", 2021, _cand(other), TitleRule(0.92, 0.0))[0]


def test_the_cut_offs_come_from_config(tmp_path):
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    assert TitleRule.from_config(cfg) == TitleRule(0.92, 0.75)
    cfg2 = dataclasses.replace(cfg, alert_title_min_coverage=0.7)
    assert TitleRule.from_config(cfg2) == TitleRule(0.92, 0.7)


def test_the_old_alert_title_rule_key_warns_once_and_is_ignored(tmp_path, capsys, monkeypatch):
    from zotwise import config as config_mod
    monkeypatch.setattr(config_mod, "_WARNED", set())
    base = f'vault_root = "{tmp_path}"\ndata_dir = "{tmp_path}"\n'
    path = tmp_path / "config.toml"
    path.write_text(base, encoding="utf-8")
    cfg = config_mod.load_config(path)
    assert (cfg.alert_title_min_ratio, cfg.alert_title_min_coverage) == (None, None)
    assert "alert_title_rule" not in capsys.readouterr().err
    path.write_text(base + "alert_title_rule = 1\nalert_title_min_ratio = 0.9\n", encoding="utf-8")
    cfg = config_mod.load_config(path)
    config_mod.load_config(path)
    assert TitleRule.from_config(cfg) == TitleRule(0.9, 0.75)
    err = capsys.readouterr().err
    assert err.count("alert_title_rule in config.toml is gone and ignored") == 1


def _many(tmp_path, per_kind=20):
    """Stored Crossref matches, `per_kind` of each stratum, every title distinct."""
    from zotwise.discovery.alerts.match import candidate_json
    conn = open_store(store_path(tmp_path))
    rows = []
    for i in range(per_kind):
        tag = f"lot{i}"
        rows.append((f"Hybrid benchmarking of quantum algorithms {tag}",                         # flip
                     f"Benchmarking hybrid quantum-classical algorithms for power grid optimization {tag}"))
        rows.append((f"Single-pass tangential flow filtration of monoclonal antibodies {tag}",    # boundary
                     f"Single-pass tangential flow filtration of monoclonal antibodies {tag}: a review"))
        rows.append((f"Membrane adsorbers for virus clearance {tag}",                             # above
                     f"Membrane adsorbers for virus clearance {tag}"))
    for n, (alert_title, crossref_title) in enumerate(rows):
        cand = _cand(crossref_title, doi=f"10.1/{n}")
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, "
                     "match_score, doi, record) VALUES (?, ?, '2026-11-20', ?, 'B Holloway - 2021', 'crossref', 1.0, "
                     "?, ?)", (f"t-{n // 10}-0", n % 10, alert_title, cand.doi, candidate_json(cand)))
    conn.commit()
    return conn


def _read(path):
    import csv
    with path.open(encoding="utf-8", newline="") as f:
        return list(csv.DictReader(f, delimiter="\t"))


def test_the_strata_are_disjoint_and_stratum_size_is_right(tmp_path):
    from zotwise.discovery.alerts.sample import draw_sample
    conn = _many(tmp_path)
    drawn = draw_sample(conn, TitleRule(), 300)
    assert len(drawn) == 60                                    # the whole store: every stratum short
    keys = [(d.now.row["msg_uid"], d.now.row["idx"]) for d in drawn]
    assert len(set(keys)) == 60
    assert {d.stratum: d.stratum_size for d in drawn} == {"flip": 20, "boundary": 20, "above": 20}
    for d in drawn:
        if d.stratum == "flip":
            assert not d.now.accepted and d.now.reason == "coverage"
        elif d.stratum == "boundary":
            assert d.now.accepted and d.now.coverage < 0.9
        else:
            assert d.now.accepted and d.now.coverage >= 0.9
    # n = 10: 4 flip, 4 boundary, 2 above.
    small = draw_sample(conn, TitleRule(), 10)
    assert [d.stratum for d in small] == ["flip"] * 4 + ["boundary"] * 4 + ["above"] * 2


def test_a_stratum_short_of_its_share_leaves_its_places_to_the_next():
    from zotwise.discovery.alerts.sample import _allocate
    assert _allocate({"flip": 500, "boundary": 500, "above": 500}, 300) == {"flip": 120, "boundary": 120, "above": 60}
    assert _allocate({"flip": 30, "boundary": 500, "above": 500}, 300) == {"flip": 30, "boundary": 210, "above": 60}
    assert _allocate({"flip": 30, "boundary": 40, "above": 500}, 300) == {"flip": 30, "boundary": 40, "above": 230}
    assert _allocate({"flip": 500, "boundary": 500, "above": 10}, 300) == {"flip": 120, "boundary": 170, "above": 10}


def test_excluded_rows_are_never_drawn_and_the_same_seed_gives_the_same_file(tmp_path):
    import io
    from argparse import Namespace
    from zotwise.discovery.alerts import command as alerts_cmd
    _many(tmp_path).close()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    out = io.StringIO()
    args = Namespace(what="match-sample", n=12, exclude=None, out=None, seed=None)
    assert alerts_cmd.alerts_command(cfg, args, out) == 0
    assert "seed 56" in out.getvalue()
    first = tmp_path / "discovery" / "match_sample.tsv"
    first_rows = _read(first)
    # One excluded by msg_uid and idx, one only by its title (a different msg_uid and idx in the file).
    by_title = dict(first_rows[1], msg_uid="x-9-9", idx="0")
    labelled = tmp_path / "match_sample_1_labelled.tsv"
    lines = [list(first_rows[0])] + [list(r.values()) for r in (first_rows[0], by_title)]
    labelled.write_text("\n".join("\t".join(x) for x in lines) + "\n", encoding="utf-8")
    args = Namespace(what="match-sample", n=300, exclude=[str(labelled)], out="match_sample_2.tsv", seed=None)
    assert alerts_cmd.alerts_command(cfg, args, io.StringIO()) == 0
    second = tmp_path / "discovery" / "match_sample_2.tsv"
    titles = {r["alert_title"] for r in _read(second)}
    assert len(titles) == 58
    assert first_rows[0]["alert_title"] not in titles and first_rows[1]["alert_title"] not in titles
    once = second.read_bytes()
    assert alerts_cmd.alerts_command(cfg, args, io.StringIO()) == 0
    assert second.read_bytes() == once
    assert {r["stratum_size"] for r in _read(second)} == {"20"}        # sizes count the excluded rows too


def test_a_labelled_file_is_not_overwritten(tmp_path):
    import io
    from argparse import Namespace
    from zotwise.discovery.alerts import command as alerts_cmd
    _many(tmp_path, per_kind=3).close()
    cfg = Config(vault_root=tmp_path, data_dir=tmp_path)
    args = Namespace(what="match-sample", n=5, exclude=None, out="match_sample_2.tsv", seed=7)
    assert alerts_cmd.alerts_command(cfg, args, io.StringIO()) == 0
    path = tmp_path / "discovery" / "match_sample_2.tsv"
    text = path.read_text(encoding="utf-8").splitlines()
    text[1] = text[1] + "correct"                  # the label column is last and empty
    path.write_text("\n".join(text) + "\n", encoding="utf-8")
    labelled = path.read_bytes()
    out = io.StringIO()
    assert alerts_cmd.alerts_command(cfg, args, out) == 1
    assert "has labels filled in; not overwritten" in out.getvalue()
    assert path.read_bytes() == labelled
