"""The no_identifier cut: candidates with nothing to find them by again."""

import io
from dataclasses import replace
from datetime import datetime, timezone

from zotwise.config import DISCOVERY_CUTS
from zotwise.discovery import command
from zotwise.discovery.cuts import BY_STORED, NO_IDENTIFIER, link_identifies, removal_sets
from zotwise.discovery.findpapers_feed import _url_ids
from zotwise.discovery.records import arxiv_of, from_crossref, from_europepmc, from_openalex, \
    from_semanticscholar, pmcid_of, pmid_of
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from discovery_fakes import crossref_item, europepmc_result, openalex_work
from related_fakes import FakeFactory
from test_discovery_prefilter import _cfg

NOW = datetime(2026, 12, 12, tzinfo=timezone.utc)


def _put(conn, title, **ids):
    return upsert(conn, Candidate(title, authors=({"family": "Lee"},), **ids), "scholar_alert", "m1", "r", NOW)


def _listing(conn, idx, cand_id, url):
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, raw_title, resolved_url, cand_id, match) "
                 "VALUES ('m1', ?, 't', ?, ?, 'unmatched')", (idx, url, cand_id))


def _store(tmp_path):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    ids = {
        "bare": _put(conn, "Nothing at all"),
        "doi": _put(conn, "Has a DOI", doi="10.1/a"),
        "arxiv_doi": _put(conn, "An arXiv DataCite DOI", doi="10.48550/arxiv.2401.01234"),
        "arxiv": _put(conn, "An arXiv ID", arxiv_id="2401.01235"),
        "pmid": _put(conn, "A PubMed ID", pmid="123"),
        "pmcid": _put(conn, "A PMC ID", pmcid="PMC9"),
        "isbn": _put(conn, "A book", isbn="9780000000002"),
        "books": _put(conn, "A Google Books link"),
        "pubmed_link": _put(conn, "A pubmed link"),
        "handle": _put(conn, "Only a handle"),
        "pii": _put(conn, "Only an Elsevier PII"),
    }
    _listing(conn, 0, ids["books"], "https://books.google.com/books?id=abc&pg=PA1")
    _listing(conn, 1, ids["pubmed_link"], "https://pubmed.ncbi.nlm.nih.gov/38000001/")
    _listing(conn, 2, ids["handle"], "https://hdl.handle.net/1721.1/12345")
    _listing(conn, 3, ids["pii"], "https://www.sciencedirect.com/science/article/pii/S0021967324001234")
    conn.commit()
    return cfg, conn, ids


def test_the_cut_is_staged_and_decided_from_stored_fields() -> None:
    assert NO_IDENTIFIER == "no_identifier" and NO_IDENTIFIER in DISCOVERY_CUTS and NO_IDENTIFIER in BY_STORED


def test_removes_only_candidates_with_no_identifier(tmp_path) -> None:
    cfg, conn, ids = _store(tmp_path)
    removed = removal_sets(conn, cfg.data_dir, {NO_IDENTIFIER}).removed[NO_IDENTIFIER]
    assert removed == {ids["bare"], ids["handle"], ids["pii"]}


def test_a_later_sighting_with_an_identifier_keeps_the_paper(tmp_path) -> None:
    cfg, conn, ids = _store(tmp_path)
    upsert(conn, Candidate("Nothing at all", authors=({"family": "Lee"},), arxiv_id="2402.00001"), "s2_similar",
           "10.1/seed", "r2", NOW)
    assert ids["bare"] not in removal_sets(conn, cfg.data_dir, {NO_IDENTIFIER}).removed[NO_IDENTIFIER]


def test_library_papers_are_never_counted(tmp_path) -> None:
    cfg, conn, ids = _store(tmp_path)
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (ids["bare"],))
    assert ids["bare"] not in removal_sets(conn, cfg.data_dir, {NO_IDENTIFIER}).removed[NO_IDENTIFIER]


def test_alert_links() -> None:
    assert link_identifies("https://books.google.de/books?id=x")
    assert link_identifies("https://arxiv.org/abs/2401.01234v2")
    assert link_identifies("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC123456/")
    assert link_identifies("https://doi.org/10.1021/acs.analchem.4c01234")
    assert not link_identifies("https://hdl.handle.net/10419/12345")
    assert not link_identifies("https://example.org/paper.pdf")


def test_identifier_parsers() -> None:
    assert pmid_of("https://pubmed.ncbi.nlm.nih.gov/38000001") == "38000001" and pmid_of(38000001) == "38000001"
    assert pmcid_of("https://www.ncbi.nlm.nih.gov/pmc/articles/pmc77") == "PMC77" and pmcid_of("77") == "PMC77"
    assert arxiv_of("http://arxiv.org/abs/2401.01234v3") == "2401.01234" and arxiv_of("2401.01234") == "2401.01234"
    assert pmid_of(None) is None and pmcid_of("") is None and arxiv_of("hep-th/9901001") is None


def test_each_source_keeps_its_identifiers() -> None:
    work = {**openalex_work("W1", None), "ids": {"pmid": "https://pubmed.ncbi.nlm.nih.gov/11",
                                                  "pmcid": "https://www.ncbi.nlm.nih.gov/pmc/articles/22"}}
    oa = from_openalex(work)
    assert oa is not None and (oa.pmid, oa.pmcid) == ("11", "PMC22")
    epmc = from_europepmc({**europepmc_result("10.1/x"), "pmid": "33", "pmcid": "PMC44"})
    assert epmc is not None and (epmc.pmid, epmc.pmcid) == ("33", "PMC44")
    s2 = from_semanticscholar({"title": "A", "externalIds": {"ArXiv": "2401.00005", "PubMed": "55",
                                                              "PubMedCentral": "66"}})
    assert s2 is not None and (s2.arxiv_id, s2.pmid, s2.pmcid) == ("2401.00005", "55", "PMC66")
    book = from_crossref({**crossref_item("10.1/book"), "ISBN": ["9780000000002", "9780000000019"]})
    assert book is not None and book.isbn == "9780000000002"
    assert _url_ids("http://arxiv.org/abs/2401.00007v1") == {"arxiv_id": "2401.00007"}
    assert _url_ids("https://pubmed.ncbi.nlm.nih.gov/77/") == {"pmid": "77"}
    assert _url_ids(None) == {}


def test_cuts_report_counts_per_feed_and_lists_the_top_20(tmp_path, monkeypatch, verbose) -> None:
    cfg, conn, ids = _store(tmp_path)
    conn.execute("UPDATE store_state SET value = '2026-01-01T00:00:00+00:00' WHERE key = 'identifiers_from'")
    conn.commit()
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: replace(cfg, discovery_cuts=()))
    out = io.StringIO()
    assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
    lines = out.getvalue().splitlines()
    head = next(i for i, ln in enumerate(lines) if ln.startswith("no_identifier: "))
    assert lines[head] == "no_identifier: off, would remove 3"
    assert lines[head + 1] == "  by feed: scholar_alert 3"
    assert lines[head + 2].startswith("  the 3 highest scoring")


def test_old_candidates_are_flagged_in_the_report(tmp_path, monkeypatch) -> None:
    cfg, conn, ids = _store(tmp_path)
    conn.execute("UPDATE store_state SET value = ? WHERE key = 'identifiers_from'",
                 (datetime(2027, 1, 1, tzinfo=timezone.utc).isoformat(),))
    conn.commit()
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: replace(cfg, discovery_cuts=(NO_IDENTIFIER,)))
    out = io.StringIO()
    assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
    assert ("no_identifier: on, removes 3; 3 of them were first seen before identifiers other than the DOI were "
            "kept (a later sighting may bring one)") in out.getvalue().splitlines()

