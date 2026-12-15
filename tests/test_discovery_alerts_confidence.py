"""The confidence flag on alert matches: the tiers from synthetic listings, a suspect left unmatched with its DOI
kept, the review sheet's order, and `alerts confidence` (`--dry-run` writes nothing, `--fill` changes no match).
No network."""

import io

from zotwise.discovery import command
from zotwise.discovery.alerts.confidence import (CONFIRMED, CONTRADICTED, HIGH, LOW, MEDIUM, SUSPECT, UNKNOWN,
                                                  confidence, first_author, rank_of, tiers_text, title_agreement)
from zotwise.discovery.alerts.confidence_fill import fill
from zotwise.discovery.alerts.match import candidate_json
from zotwise.discovery.alerts.matching import MatchReport, listing_sink, rated
from zotwise.discovery.alerts.resolve import Resolution
from zotwise.discovery.alerts.review import HEADER, sheet_rows
from zotwise.discovery.store import Candidate, open_store, store_path

from related_fakes import FakeFactory
from test_discovery_cuts import _retired_store

LONG = ("Continuous capture of a monoclonal antibody on a multi-column protein A system with periodic counter-current "
        "loading and an in-line viral inactivation step")


def _listing(title, line="J Holloway, A Smith - Journal of Chromatography A, 2026"):
    return {"raw_title": title, "raw_authors_venue": line}


def _rec(title, family="Holloway", given="Jane", year=2026, doi="10.1016/j.chroma.2026.1"):
    return Candidate(title=title, doi=doi, authors=({"family": family, "given": given},), year=year)


def test_a_title_scholar_cut_off_still_agrees():
    assert title_agreement(LONG[:118] + "…", LONG) == 1.0
    assert title_agreement(LONG[:118] + " ...", LONG) == 1.0
    assert title_agreement("Something else entirely about yeast", LONG) < 0.75


def test_an_identifier_match_with_a_cut_off_title_is_high():
    assert confidence(_listing(LONG[:118] + "…"), _rec(LONG), "doi_in_url", None) == HIGH
    # The title cut off and no author line: still high on the identifier and the title.
    assert confidence(_listing(LONG[:118] + "…", ""), _rec(LONG), "page", None) == HIGH


def test_a_given_name_written_as_the_surname_is_not_a_contradiction():
    line = "M Łukasz, A Smith - Journal of Chromatography A, 2026"
    rec = _rec(LONG, family="Michalski", given="Łukasz")
    assert first_author(line, rec) == CONFIRMED
    assert first_author("P Nowak - Journal of Chromatography A, 2026", rec) == CONTRADICTED
    assert first_author("", rec) == UNKNOWN


def test_a_rank_six_title_match_with_another_title_and_author_is_a_suspect():
    listing = _listing("Membrane adsorbers for virus clearance in downstream processing",
                       "P Nowak, R Lee - Biotechnology Progress, 2025")
    rec = _rec("Cell line development for bispecific antibodies", family="Garcia", given="Maria")
    assert confidence(listing, rec, "crossref", 6) == SUSPECT
    assert rank_of("title rank 6") == 6 and rank_of("doi in url") is None


def test_title_search_tiers():
    title = "Membrane adsorbers for virus clearance"
    listing = _listing(title, "J Holloway - Biotechnology Progress, 2026")
    assert confidence(listing, _rec(title), "crossref", 1) == HIGH
    assert confidence(listing, _rec(title), "crossref", 6) == MEDIUM          # rank 4 to 10: at most medium
    assert confidence(listing, _rec(title, year=2019), "crossref", 1) == MEDIUM
    assert confidence(listing, _rec(title, family="Nowak", given="Piotr"), "crossref", 1) == LOW


def test_a_suspect_ends_unmatched_with_its_doi_kept(tmp_path):
    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES ('m1', 'a', '2026-11-20', "
                 "'parsed')")
    row = {"msg_uid": "m1", "idx": 0, "raw_title": "Membrane adsorbers for virus clearance",
           "raw_authors_venue": "P Nowak - Biotechnology Progress, 2025"}
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) "
                 "VALUES ('m1', 0, '2026-11-20', ?, ?)", (row["raw_title"], row["raw_authors_venue"]))
    rec = _rec("Cell line development for bispecific antibodies", family="Garcia", doi="10.1002/WRONG.1")
    res = rated(row, Resolution("crossref", rec, "title rank 6", "10.1002/wrong.1", 0.8, rank=6))
    assert res.match == "unmatched" and res.cand is None and res.confidence == SUSPECT
    assert res.note == "doubtful match: 10.1002/wrong.1" and res.resolved_from == "10.1002/wrong.1"
    listing_sink(conn)(("m1", 0), res)
    got = conn.execute("SELECT match, doi, record, match_note, resolved_from, confidence FROM alert_listings").fetchone()
    assert tuple(got) == ("unmatched", None, None, "doubtful match: 10.1002/wrong.1", "10.1002/wrong.1", SUSPECT)
    kept = rated(row, Resolution("doi_in_url", _rec("Membrane adsorbers for virus clearance"), "doi in url"))
    assert kept.match == "doi_in_url" and kept.confidence == HIGH
    assert rated(row, Resolution("ignored", note="not a paper: notice")).confidence is None


def test_the_run_lines_count_the_tiers():
    report = MatchReport(crossref=2)
    report.tiers.update([HIGH, HIGH, SUSPECT])
    assert tiers_text(report.tiers) == "confidence high 2, medium 0, low 0, suspect 1"
    assert command_kinds(report).endswith("; confidence high 2, medium 0, low 0, suspect 1")


def command_kinds(report):
    from zotwise.discovery.alerts.command import kinds_text
    return kinds_text(report)


def _stored(conn):
    """Two listings matched before the flag: one right, one a stored suspect; and their rematch results."""
    conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES ('m1', 'a', '2026-11-20', "
                 "'parsed')")
    good = _rec("Membrane adsorbers for virus clearance", doi="10.1/good")
    bad = _rec("Cell line development for bispecific antibodies", family="Garcia", doi="10.1/bad")
    for idx, title, line, rec, note in (
            (0, "Membrane adsorbers for virus clearance", "J Holloway - Biotechnol Prog, 2026", good, "doi in url"),
            (1, "Protein A resin lifetime in continuous capture", "P Nowak - Biotechnol Prog, 2026", bad,
             "title rank 6")):
        match = "doi_in_url" if idx == 0 else "crossref"
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, doi, "
                     "record, match_note) VALUES ('m1', ?, '2026-11-20', ?, ?, ?, ?, ?, ?)",
                     (idx, title, line, match, rec.doi, candidate_json(rec), note))
        conn.execute("INSERT INTO alert_resolve (msg_uid, idx, match, doi, record, match_note, rank) "
                     "VALUES ('m1', ?, ?, ?, ?, ?, ?)", (idx, match, rec.doi, candidate_json(rec), note,
                                                         6 if idx else None))
    conn.commit()


def test_fill_stores_the_flag_and_changes_no_match(tmp_path):
    conn = open_store(store_path(tmp_path))
    _stored(conn)
    before = [tuple(r) for r in conn.execute("SELECT match, doi, record, match_note FROM alert_listings ORDER BY idx")]
    dry = fill(conn, write=False)
    assert dry["alert_listings"] == ({HIGH: 1, SUSPECT: 1}, 2)
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE confidence IS NOT NULL").fetchone()[0] == 0
    fill(conn, write=True)
    assert [tuple(r) for r in conn.execute("SELECT match, doi, record, match_note FROM alert_listings "
                                           "ORDER BY idx")] == before
    assert [r[0] for r in conn.execute("SELECT confidence FROM alert_listings ORDER BY idx")] == [HIGH, SUSPECT]
    assert [r[0] for r in conn.execute("SELECT confidence FROM alert_resolve ORDER BY idx")] == [HIGH, SUSPECT]
    assert fill(conn, write=True)["alert_listings"][1] == 0          # a second fill sets nothing


def test_the_review_sheet_lists_suspects_and_lows_first(tmp_path):
    conn = open_store(store_path(tmp_path))
    _stored(conn)
    fill(conn, write=True)
    rows = sheet_rows(conn)
    col = HEADER.index("confidence")
    assert [r[col] for r in rows] == [SUSPECT, HIGH]


def test_the_confidence_command(tmp_path, monkeypatch):
    cfg, conn, _ = _retired_store(tmp_path)
    _stored(conn)
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: cfg)

    def run(*argv):
        out = io.StringIO()
        return command.discovery_main(["alerts", "confidence", *argv], out, FakeFactory()), out.getvalue()

    code, text = run("--dry-run")
    assert code == 0 and "listings: 2 matched; confidence high 1, medium 0, low 0, suspect 1; flag would set on 2" in text
    assert run()[0] == 2
    code, text = run("--fill")
    assert code == 0 and "no match changed" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE confidence IS NOT NULL").fetchone()[0] == 2
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match = 'unmatched'").fetchone()[0] == 0


def test_only_the_alerts_first_author_confirms():
    rec = _rec(LONG, family="Holloway", given="Jane")
    assert first_author("J Holloway, A Smith - Journal of Chromatography A, 2026", rec) == CONFIRMED
    # Holloway is on the line, but as the second author: the record's first author is not the alert's.
    assert first_author("A Smith, J Holloway - Journal of Chromatography A, 2026", rec) == CONTRADICTED
    # The given name counts only against the alert's first author too.
    rec = _rec(LONG, family="Michalski", given="Łukasz")
    assert first_author("P Nowak, M Łukasz - Journal of Chromatography A, 2026", rec) == CONTRADICTED


def test_fill_rerates_a_stored_match_by_the_first_author_alone_and_unmatches_none(tmp_path):
    conn = open_store(store_path(tmp_path))
    conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES ('m1', 'a', '2026-11-20', "
                 "'parsed')")
    rec = _rec("Cell line development for bispecific antibodies", doi="10.1/second")
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue, match, doi, "
                 "record, match_note, confidence) VALUES ('m1', 0, '2026-11-20', ?, ?, 'crossref', ?, ?, "
                 "'title rank 2', 'low')",
                 ("Protein A resin lifetime in continuous capture", "P Nowak, J Holloway - Biotechnol Prog, 2026",
                  rec.doi, candidate_json(rec)))
    conn.commit()
    fill(conn, write=True)
    row = conn.execute("SELECT match, doi, confidence FROM alert_listings").fetchone()
    assert tuple(row) == ("crossref", "10.1/second", SUSPECT)       # flagged, still matched
