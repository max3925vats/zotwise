"""The Scholar Alert parser, on synthetic fixtures and, when present, scrubbed real ones."""

import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from zotwise.config import CONFIG_PATH, ConfigError, load_config
from zotwise.discovery.alerts.parse import (ALERT_PARSER_VERSION, NOT_ALERT, PARSED, UNPARSED, parse_cached,
                                             parse_message, split_author_line, target_url)
from zotwise.discovery.store import open_store, store_path

FIXTURES = Path(__file__).parent / "fixtures" / "scholar_alerts"
T0 = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)


def _parse(name):
    return parse_message((FIXTURES / f"{name}.eml").read_bytes())


def test_rel_author_alert_with_a_pdf_supplementary_target():
    m = _parse("rel_author_pdf")
    assert (m.status, m.kind, m.alert_query) == (PARSED, "rel", "Ada Quill")
    assert m.subject == "Ada Quill - new related research" and m.date == "2021-08-12T17:15:00+00:00"
    first, second = m.listings
    assert first.format == "PDF" and first.title == "Supplementary data: folding of invented barrel proteins"
    assert first.url == ("https://www.biorxiv.org/content/biorxiv/early/2021/07/15/2021.07.15.452481/DC1/embed/"
                         "media-1.pdf?download=true")
    assert first.kind == "rel" and first.authors_venue == "T Pinecone, H Larkspur, J Wren - bioRxiv, 2021"
    assert first.snippet == "We describe an invented barrel design method …"     # <br> to space, ellipsis kept
    assert second.format is None and second.url == "https://www.nature.com/articles/s41586-021-99999-9"
    line = split_author_line(second.authors_venue)
    assert line.first_surname == "Nass" and line.first_initials == "M" and line.year == 2021


def test_art_alert_base64_with_entities():
    m = _parse("art_author")
    assert (m.status, m.kind, m.alert_query) == (PARSED, "art", "Bram Holloway")
    (x,) = m.listings
    line = split_author_line(x.authors_venue)
    assert line.venue == "Industrial & Engineering Chemistry Research" and not line.venue_truncated
    assert line.authors == ("B Holloway", "C Delacroix-Smith")


def test_kw_alert_with_ten_listings():
    m = _parse("kw_query")
    assert (m.status, m.kind, m.alert_query) == (PARSED, "kw", '"protein a" chromatography')
    assert len(m.listings) == 10
    assert [x.title for x in m.listings][:2] == ["Invented chromatography result number 0",
                                                 "Invented chromatography result number 1"]
    assert m.listings[3].url == "https://arxiv.org/abs/2109.00003v2"


def test_cit_alert_with_citation_and_truncated_lines():
    m = _parse("cit_alert")
    assert (m.status, m.kind, m.alert_query) == (PARSED, "cit", "Cora Vance - new citations")
    linked, citation, cut_authors, cut_venue = m.listings
    assert citation.format == "CITATION" and citation.url is None and citation.kind is None
    assert citation.title == "An uncited book chapter on fictional filtration"
    assert split_author_line(citation.authors_venue).year == 2020
    line = split_author_line(cut_authors.authors_venue)
    assert line.venue is None and line.year is None and line.first_surname == "Tamsin" and len(line.authors) == 4
    line = split_author_line(cut_venue.authors_venue)
    assert line.venue == "Proteins: Structure, Function, and" and line.venue_truncated and line.year == 2021


def test_a_notice_is_not_an_alert_and_unknown_markup_is_unparsed():
    assert _parse("confirmation").status == NOT_ALERT
    m = _parse("unknown_markup")
    assert m.status == UNPARSED and m.listings == []


def test_target_url_unwraps_and_keeps_direct_links():
    assert target_url("https://scholar.google.com/scholar_url?url=https%3A%2F%2Fx.org%2Fa%3Fb%3D1&folt=kw") == \
        ("https://x.org/a?b=1", "kw")
    assert target_url("https://x.org/direct") == ("https://x.org/direct", None)
    assert target_url(None) == (None, None)


def _cache(tmp_path, names):
    conn = open_store(store_path(tmp_path))
    for i, name in enumerate(names):
        rel = Path("discovery") / "alerts_raw" / "tag" / "2021-08" / f"1-{i}.eml"
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(FIXTURES / f"{name}.eml", tmp_path / rel)
        conn.execute("INSERT INTO alert_messages (msg_uid, account, uidvalidity, uid, path, alert_date) "
                     "VALUES (?, 'tag', 1, ?, ?, '2021-08-12T00:00:00+00:00')", (f"tag-1-{i}", i, str(rel)))
    conn.commit()
    return conn


ALL = ["rel_author_pdf", "art_author", "kw_query", "cit_alert", "confirmation", "unknown_markup"]


def test_parse_cached_writes_rows_and_counts(tmp_path):
    conn = _cache(tmp_path, ALL)
    report = parse_cached(conn, tmp_path, T0)
    assert (report.parsed, report.unparsed, report.not_alert, report.listings) == (4, 1, 1, 17)
    assert report.unparsed_ids == ["tag-1-5"]
    row = conn.execute("SELECT * FROM alert_messages WHERE msg_uid = 'tag-1-0'").fetchone()
    assert (row["status"], row["kind"], row["alert_query"], row["listings"]) == ("parsed", "rel", "Ada Quill", 2)
    assert row["parser_version"] == ALERT_PARSER_VERSION and row["alert_date"] == "2021-08-12T17:15:00+00:00"
    idx = [r[0] for r in conn.execute("SELECT idx FROM alert_listings WHERE msg_uid = 'tag-1-2' ORDER BY idx")]
    assert idx == list(range(10))
    assert conn.execute("SELECT COUNT(*) FROM alert_listings WHERE match IS NOT NULL").fetchone()[0] == 0


def test_reparse_is_idempotent_and_keeps_matches(tmp_path):
    conn = _cache(tmp_path, ["rel_author_pdf"])
    parse_cached(conn, tmp_path, T0)
    conn.execute("UPDATE alert_listings SET cand_id = 9, match = 'crossref', match_score = 0.95 WHERE idx = 1")
    conn.commit()
    assert parse_cached(conn, tmp_path, T0).parsed == 0          # nothing due
    before = [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")]
    assert parse_cached(conn, tmp_path, T0, reparse=True).parsed == 1
    assert [tuple(r) for r in conn.execute("SELECT * FROM alert_listings ORDER BY idx")] == before


def test_a_version_bump_reparses(tmp_path):
    conn = _cache(tmp_path, ["rel_author_pdf", "kw_query"])
    parse_cached(conn, tmp_path, T0)
    assert parse_cached(conn, tmp_path, T0, version=ALERT_PARSER_VERSION + 1).parsed == 2
    assert {r[0] for r in conn.execute("SELECT parser_version FROM alert_messages")} == {ALERT_PARSER_VERSION + 1}


def test_a_missing_cache_file_is_counted(tmp_path):
    conn = _cache(tmp_path, ["kw_query"])
    for p in (tmp_path / "discovery").rglob("*.eml"):
        p.unlink()
    assert parse_cached(conn, tmp_path, T0).missing == 1


# Why the real-message test has nothing to run on, so a broken config.toml is not read as "no fixtures". A
# missing config.toml (CI's state) is no fixtures, not a broken config; neither reason carries a path.
NO_CONFIG = "config.toml unusable"
NO_FIXTURES = "no scrubbed real alert fixtures in <data_dir>/discovery/alert_fixtures"


def _real_fixtures(path=CONFIG_PATH):
    if not path.exists():
        return [f"{NO_FIXTURES} (no config.toml)"]
    try:
        cfg = load_config(path)
    except ConfigError as exc:
        return [f"{NO_CONFIG}: {str(exc).replace(str(path), 'config.toml')}"]
    return sorted((cfg.data_dir / "discovery" / "alert_fixtures").glob("*.eml"))


def test_the_skip_reasons_tell_a_missing_config_from_a_broken_one(tmp_path):
    missing = _real_fixtures(tmp_path / "config.toml")
    assert missing == [f"{NO_FIXTURES} (no config.toml)"]
    (tmp_path / "config.toml").write_text("not = [valid", encoding="utf-8")
    (broken,) = _real_fixtures(tmp_path / "config.toml")
    assert broken.startswith(f"{NO_CONFIG}: ") and str(tmp_path) not in broken, broken


@pytest.mark.reads_alert_fixtures
@pytest.mark.parametrize("path", _real_fixtures() or [None])
def test_scrubbed_real_messages_parse(path):
    """Runs on the untracked scrubbed real messages when present; skipped otherwise. A message that is not an
    alert (a Scholar notice) is kept as a fixture only under a name with "notice" in it; any other is an alert,
    and the parser must read it."""
    if path is None:
        pytest.skip(NO_FIXTURES)
    if isinstance(path, str):
        pytest.skip(path)
    m = parse_message(path.read_bytes())
    if "notice" in path.name:
        assert m.status == NOT_ALERT, f"{path.name}: a notice read as an alert"
        return
    assert m.status == PARSED, f"{path.name}: {m.status}"
    assert any(x.title and x.authors_venue for x in m.listings)


def test_reparse_keeps_the_matched_doi_and_record(tmp_path):
    conn = _cache(tmp_path, ["rel_author_pdf"])
    parse_cached(conn, tmp_path, T0)
    conn.execute("UPDATE alert_listings SET cand_id = 9, match = 'crossref', match_score = 0.95, doi = '10.1/x', "
                 "record = '{\"title\": \"T\"}' WHERE idx = 1")
    conn.commit()
    parse_cached(conn, tmp_path, T0, reparse=True)
    row = conn.execute("SELECT doi, record FROM alert_listings WHERE idx = 1").fetchone()
    assert tuple(row) == ("10.1/x", '{"title": "T"}')


def test_reparse_keeps_every_match_field_of_an_unchanged_listing(tmp_path):
    conn = _cache(tmp_path, ["rel_author_pdf"])
    parse_cached(conn, tmp_path, T0)
    conn.execute("UPDATE alert_listings SET cand_id = 9, match = 'page', match_score = 0.9, doi = '10.1/x', "
                 "record = '{}', match_note = 'followed a landing page', resolved_from = '10.1101/pre', "
                 "confidence = 'medium' WHERE idx = 1")
    conn.commit()
    before = dict(conn.execute("SELECT * FROM alert_listings WHERE idx = 1").fetchone())
    parse_cached(conn, tmp_path, T0, reparse=True)
    after = dict(conn.execute("SELECT * FROM alert_listings WHERE idx = 1").fetchone())
    assert after == before
    assert (after["match_note"], after["resolved_from"], after["confidence"]) == (
        "followed a landing page", "10.1101/pre", "medium")


def test_an_unknown_charset_is_read_as_utf8_not_a_crash(tmp_path):
    raw = (FIXTURES / "kw_query.eml").read_bytes().replace(b'charset="utf-8"', b'charset="x-no-such-charset"')
    assert b"x-no-such-charset" in raw
    m = parse_message(raw)
    # An unknown charset is read as UTF-8, so this mostly ASCII message still gives its listings.
    assert m.status == PARSED and m.listings
