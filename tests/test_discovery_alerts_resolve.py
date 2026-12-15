"""The alert resolver on recorded responses: registration (OpenAlex, Crossref, DataCite), converted identifiers,
the record checks and following, the page step and the title search's order. No network."""

from zotwise.discovery.alerts.match import (CROSSREF, DOI_IN_URL, ID_CONVERTED, IGNORED, PAGE, UNMATCHED,
                                             TitleRule)
from zotwise.discovery.alerts.page import DEFAULT_PAGE_HOSTS, NEVER, Pages, doi_in_page
from zotwise.discovery.alerts.preprint import PreprintFinder
from zotwise.discovery.alerts.registry import Registry
from zotwise.discovery.alerts.resolve import Resolver

from alert_fakes import FakeCrossref, FakeJson, FakeOpenAlex, cr_item, datacite_body, oa_work

TITLE = "Hydrophobic interaction chromatography of bispecific antibodies"
EPMC = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"


def _resolver(oa=None, cr=None, dc=None, epmc=None, pages=None):
    reg = Registry(oa or FakeOpenAlex(), cr or FakeCrossref(), dc, epmc)
    return Resolver(reg, TitleRule(), pages, PreprintFinder(reg, TitleRule()))


def test_a_doi_known_to_openalex_is_taken_from_the_link():
    oa = FakeOpenAlex({"10.1038/s41586-021-1": oa_work("10.1038/s41586-021-1", title=TITLE)})
    res = _resolver(oa).by_link("https://www.nature.com/articles/s41586-021-1")
    assert res.match == DOI_IN_URL and res.cand.doi == "10.1038/s41586-021-1" and res.note == "nature id"


def test_a_doi_known_only_to_crossref_is_taken():
    cr = FakeCrossref({"10.1021/acs.jcim.6c99999": cr_item("10.1021/acs.jcim.6c99999", title=TITLE)})
    res = _resolver(cr=cr).by_link("https://pubs.acs.org/doi/10.1021/acs.jcim.6c99999")
    assert res.match == DOI_IN_URL and res.cand.doi == "10.1021/acs.jcim.6c99999"


def test_a_doi_known_only_to_datacite_is_taken():
    doi = "10.48550/arxiv.2109.01278"
    dc = FakeJson({f"https://api.datacite.org/dois/{doi}": datacite_body(doi, TITLE, "Preprint")})
    res = _resolver(dc=dc).by_link("https://arxiv.org/abs/2109.01278v2")
    assert res.match == DOI_IN_URL and res.cand.doi == doi and res.cand.is_preprint


def test_trailing_segments_are_dropped_until_a_registered_doi():
    oa = FakeOpenAlex({"10.1093/nar/gkab434": oa_work("10.1093/nar/gkab434", title=TITLE)})
    res = _resolver(oa).by_link("https://academic.oup.com/nar/article/49/W1/W1/6290544/10.1093/nar/gkab434/6290544")
    assert res.cand.doi == "10.1093/nar/gkab434" and "trimmed" in res.note


def test_an_unregistered_doi_falls_through_to_nothing():
    assert _resolver().by_link("https://pubs.acs.org/doi/10.1021/unknown") is None


def test_a_pii_with_one_crossref_result_converts_and_two_do_not():
    cr = FakeCrossref({"10.1016/j.gce.2021.08.001": cr_item("10.1016/j.gce.2021.08.001", title=TITLE)},
                      pii={"S2666952821000522": ["10.1016/j.gce.2021.08.001"],
                           "S0003267021001859": ["10.1016/a", "10.1016/b"]})
    r = _resolver(cr=cr)
    res = r.by_link("https://www.sciencedirect.com/science/article/pii/S2666952821000522")
    assert res.match == ID_CONVERTED and res.cand.doi == "10.1016/j.gce.2021.08.001"
    assert res.resolved_from == "pii:S2666952821000522"
    assert r.by_link("https://www.sciencedirect.com/science/article/pii/S0003267021001859") is None


def test_pubmed_by_openalex_then_europe_pmc():
    oa = FakeOpenAlex({"10.1002/jmr.3052": oa_work("10.1002/jmr.3052", title=TITLE)}, pmids={"37610054": "10.1002/jmr.3052"})
    res = _resolver(oa).by_link("https://europepmc.org/article/med/37610054")
    assert res.match == ID_CONVERTED and res.cand.doi == "10.1002/jmr.3052"
    epmc = FakeJson({"EXT_ID:42844911 AND SRC:MED": {"resultList": {"result": [{"doi": "10.1002/x.1"}]}}})
    oa2 = FakeOpenAlex({"10.1002/x.1": oa_work("10.1002/x.1", title=TITLE)})
    res = _resolver(oa2, epmc=epmc).by_link("https://pubmed.ncbi.nlm.nih.gov/42844911/")
    assert res.cand.doi == "10.1002/x.1" and epmc.calls[0][0] == EPMC


def test_a_research_square_link_without_a_version_takes_the_latest_registered():
    items = {f"10.21203/rs.3.rs-72626/v{n}": cr_item(f"10.21203/rs.3.rs-72626/v{n}", title=TITLE,
                                                    work_type="posted-content") for n in (1, 2)}
    res = _resolver(cr=FakeCrossref(items)).by_link("https://www.researchsquare.com/article/rs-72626/latest.pdf")
    assert res.cand.doi == "10.21203/rs.3.rs-72626/v1"
    assert _resolver(cr=FakeCrossref(items)).finish(res).cand.doi == "10.21203/rs.3.rs-72626/v2"


def test_ignored_links_never_resolve():
    res = _resolver().by_link("https://patents.google.com/patent/US20200056102A1/en")
    assert res.match == IGNORED and res.note == "patent" and res.cand is None


def test_a_peer_review_is_followed_by_relation_and_by_suffix():
    paper = cr_item("10.1039/d1cb00085c", title=TITLE)
    review = cr_item("10.1039/d1cb00085c/v2/response1", title=f"Author response for {TITLE}", work_type="peer-review",
                     relation={"is-review-of": [{"id-type": "doi", "id": "10.1039/d1cb00085c"}]})
    cr = FakeCrossref({"10.1039/d1cb00085c": paper, "10.1039/d1cb00085c/v2/response1": review})
    res = _resolver(cr=cr).by_link("https://pubs.rsc.org/en/content/articlelanding/2021/cb/10.1039/d1cb00085c/v2/response1")
    assert res.cand.doi == "10.1039/d1cb00085c" and "followed from review" in res.note
    assert res.resolved_from == "10.1039/d1cb00085c/v2/response1"
    del review["relation"]
    cr2 = FakeCrossref({"10.1039/d1cb00085c": paper, "10.1039/d1cb00085c/v2/response1": review})
    res = _resolver(cr=cr2).by_link("https://doi.org/10.1039/d1cb00085c/v2/response1")
    assert res.cand.doi == "10.1039/d1cb00085c" and "followed from review" in res.note


def test_a_correction_is_followed_to_its_paper():
    paper = cr_item("10.1021/acs.est.1c00001", title=TITLE)
    notice = cr_item("10.1021/acs.est.1c09999", title=f"Correction to {TITLE}",
                     **{"update-to": [{"DOI": "10.1021/acs.est.1c00001", "type": "correction"}]})
    oa = FakeOpenAlex({"10.1021/acs.est.1c09999": oa_work("10.1021/acs.est.1c09999", title=f"Correction to {TITLE}",
                                                          work_type="erratum")})
    cr = FakeCrossref({"10.1021/acs.est.1c00001": paper, "10.1021/acs.est.1c09999": notice})
    res = _resolver(oa, cr).by_link("https://pubs.acs.org/doi/10.1021/acs.est.1c09999")
    assert res.cand.doi == "10.1021/acs.est.1c00001" and "followed from notice" in res.note


def test_a_component_gives_its_parent():
    cr = FakeCrossref({"10.1371/journal.pone.0123456": cr_item("10.1371/journal.pone.0123456", title=TITLE),
                       "10.1371/journal.pone.0123456.g001": cr_item("10.1371/journal.pone.0123456.g001", title="Fig 1",
                                                                    work_type="component")})
    res = _resolver(cr=cr).by_link("https://doi.org/10.1371/journal.pone.0123456.g001")
    assert res.cand.doi == "10.1371/journal.pone.0123456" and "parent of component" in res.note


def test_a_dataset_is_rejected_and_the_title_search_takes_over():
    cr = FakeCrossref({"10.2210/pdb6c0b/pdb": cr_item("10.2210/pdb6c0b/pdb", title=TITLE, work_type="dataset")},
                      search=lambda q, p: [cr_item("10.1126/science.aax3102", title=TITLE)])
    r = _resolver(cr=cr)
    assert r.by_link("https://doi.org/10.2210/pdb6c0b/pdb") is None
    res = r.by_title(TITLE, "Holloway", 2026)
    assert res.match == CROSSREF and res.cand.doi == "10.1126/science.aax3102" and res.rank == 1


def test_a_retracted_paper_and_a_withdrawn_preprint_are_ignored():
    oa = FakeOpenAlex({"10.1021/r": oa_work("10.1021/r", title=TITLE, retracted=True)})
    res = _resolver(oa).by_link("https://pubs.acs.org/doi/10.1021/r")
    assert res.match == IGNORED and res.note == "retracted"
    w = cr_item("10.26434/chemrxiv-2021-abc12", title=TITLE, work_type="posted-content",
                **{"updated-by": [{"DOI": "10.26434/chemrxiv-2021-abc12-w", "type": "withdrawal"}]})
    res = _resolver(cr=FakeCrossref({"10.26434/chemrxiv-2021-abc12": w})).by_link(
        "https://chemrxiv.org/engage/chemrxiv/article-details/x?doi=10.26434/chemrxiv-2021-abc12")
    assert res.match == IGNORED and res.note == "withdrawn"


def test_the_title_search_prefers_the_article_over_a_preprint_and_a_proceedings_record():
    items = [cr_item("10.26434/chemrxiv-1", title=TITLE, work_type="posted-content"),
             cr_item("10.1109/conf.1", title=TITLE, work_type="proceedings-article"),
             cr_item("10.9/other", title="Something else entirely"),
             cr_item("10.1016/j.chroma.2026.1", title=TITLE)]
    cr = FakeCrossref(search=lambda q, p: items)
    res = _resolver(cr=cr).by_title(TITLE, "Holloway", 2026)
    assert res.cand.doi == "10.1016/j.chroma.2026.1" and res.rank == 4 and res.note == "title rank 4"
    assert cr.calls[0][1]["rows"] == "10"


def test_no_title_match_is_unmatched():
    res = _resolver(cr=FakeCrossref(search=lambda q, p: [cr_item("10.9/x", title="Unrelated")])).by_title(
        TITLE, "Holloway", 2026)
    assert res.match == UNMATCHED and res.cand is None


def _pages(answers):
    web = FakeJson(answers)
    return Pages(("iopscience.iop.org", "sciencedirect.com", "mdpi.com"), lambda host: web), web


def test_the_page_step_on_an_allowed_host_a_refused_host_and_a_404():
    url = "https://iopscience.iop.org/article/page-10431"
    html = '<html><head><meta name="citation_doi" content="10.3390/ijms272210431"></head></html>'
    pages, web = _pages({url: html, "https://iopscience.iop.org/gone": 404})
    oa = FakeOpenAlex({"10.3390/ijms272210431": oa_work("10.3390/ijms272210431", title=TITLE)})
    res = _resolver(oa, pages=pages).by_link(url)
    assert res.match == PAGE and res.cand.doi == "10.3390/ijms272210431"
    assert pages.answered["iopscience.iop.org"] == 1
    # ScienceDirect and MDPI are never asked, even when listed; a 404 ends the step.
    assert _resolver(pages=pages).by_link("https://www.sciencedirect.com/science/article/abs/x") is None
    assert _resolver(pages=pages).by_link("https://www.mdpi.com/1422-0067/27/22/10431") is None
    assert _resolver(pages=pages).by_link("https://iopscience.iop.org/gone") is None
    assert [u for u, _ in web.calls] == [url, "https://iopscience.iop.org/gone"]


def test_a_blocked_page_is_counted():
    pages, _ = _pages({"https://iopscience.iop.org/x": 403})
    assert _resolver(pages=pages).by_link("https://iopscience.iop.org/x") is None
    assert pages.blocked["iopscience.iop.org"] == 1


def test_mdpi_is_never_read_and_not_in_the_default_list():
    assert "mdpi.com" in NEVER and "mdpi.com" not in DEFAULT_PAGE_HOSTS


def test_doi_in_page_reads_meta_tags_and_ieee_metadata():
    assert doi_in_page('<meta content="doi:10.1088/2058-9565/aebe64" name="dc.identifier">') == "10.1088/2058-9565/aebe64"
    assert doi_in_page('<meta property="prism.doi" content="10.5772/intechopen.1012645"/>') == "10.5772/intechopen.1012645"
    assert doi_in_page('xplGlobal.document.metadata={"doi":"10.1109/BMEiCON70815.2026.11773065"};') == \
        "10.1109/bmeicon70815.2026.11773065"
    assert doi_in_page("<html>no doi</html>") is None


def test_a_book_pdf_at_a_page_falls_to_the_title_search():
    book = cr_item("10.1007/978-1-0716-2043-4", title="Protein Downstream Processing", work_type="book")
    r = _resolver(cr=FakeCrossref({"10.1007/978-1-0716-2043-4": book}))
    assert r.by_link("https://link.springer.com/content/pdf/10.1007/978-1-0716-2043-4.pdf#page=181") is None
    assert r.by_link("https://link.springer.com/book/10.1007/978-1-0716-2043-4").cand.doi == "10.1007/978-1-0716-2043-4"


def test_a_trimmed_doi_that_names_a_journal_is_not_the_paper():
    journal = cr_item("10.9999/jrnl", title="Journal of Things", work_type="journal")
    r = _resolver(cr=FakeCrossref({"10.9999/jrnl": journal}))
    assert r.by_link("https://example.org/doi/10.9999/jrnl/12345") is None


def test_a_page_that_keeps_failing_ends_the_page_step_and_its_host_rests_after_three():
    web = FakeJson(fail=True)
    pages = Pages(("iopscience.iop.org",), lambda host: web)
    r = _resolver(pages=pages)
    for n in "abcd":
        assert r.by_link(f"https://iopscience.iop.org/{n}") is None       # the title search takes over, never "later"
    assert len(web.calls) == 3                                     # the fourth is not asked: the host rests


def test_a_retraction_only_crossref_records_is_caught_on_every_kept_doi():
    oa = FakeOpenAlex({"10.1021/quiet": oa_work("10.1021/quiet", title=TITLE)})        # OpenAlex: a plain article
    cr = FakeCrossref({"10.1021/quiet": cr_item("10.1021/quiet", title=TITLE,
                                               **{"updated-by": [{"DOI": "10.1021/r", "type": "retraction"}]})})
    r = _resolver(oa, cr)
    res = r.by_link("https://pubs.acs.org/doi/10.1021/quiet")
    assert res.match == IGNORED and res.note == "retracted"
    assert r.reg.counts["crossref check"] == 1


def test_retraction_watch_entries_count_with_or_without_a_notice_doi():
    import pytest
    from zotwise.discovery.alerts.registry import crossref_record
    for entry, flag in (({"source": "retraction-watch", "type": "retraction", "record-id": 51234,
                          "DOI": "10.1021/acs.est.1c99998"}, "retracted"),
                        ({"source": "retraction-watch", "type": "Retraction", "record-id": 51235}, "retracted"),
                        ({"source": "retraction-watch", "type": "withdrawal", "record-id": 51236}, "withdrawn"),
                        ({"source": "publisher", "type": "retraction", "DOI": "10.1021/r"}, "retracted")):
        rec = crossref_record(cr_item("10.1021/acs.est.1c00001", title=TITLE, **{"updated-by": [entry]}))
        assert getattr(rec, flag), entry
    correction = crossref_record(cr_item("10.1021/x", title=TITLE, **{"updated-by": [
        {"source": "retraction-watch", "type": "correction", "record-id": 1}]}))
    assert not correction.retracted and not correction.withdrawn
    with pytest.raises(AssertionError):
        assert crossref_record(cr_item("10.1021/y", title=TITLE)).retracted


def test_a_doi_outside_ascii_is_sent_percent_encoded():
    doi = "10.1590/s0100-879x2003000100002-ê"
    cr = FakeCrossref({doi: cr_item(doi, title=TITLE)})
    r = _resolver(cr=cr)
    rec = r.reg.lookup(doi)
    assert rec is not None and rec.cand.doi == doi
    asked = [url for url, _ in cr.calls if "/works/" in url]
    assert asked == ["https://api.crossref.org/works/10.1590/s0100-879x2003000100002-%C3%AA"]
    asked[0].encode("ascii")                                    # sendable as it is


def test_a_value_that_is_not_a_doi_is_never_asked_and_counts_as_not_registered():
    citation = ("ruggiero m. gcmaf in radiation therapy. int j radiol radiat ther. 2024;11(3):77-80. "
                "doi: 10.15406/ijrrt.2024.11.00390")
    cr, dc = FakeCrossref(), FakeJson()
    r = _resolver(cr=cr, dc=dc)
    assert r.reg.lookup(citation) is None and r.reg.crossref_item(citation) is None
    assert cr.calls == [] and dc.calls == []


def test_an_openalex_record_takes_crossrefs_peer_review_or_component_type_and_is_followed():
    paper = cr_item("10.1039/d1cb00085c", title=TITLE)
    review = cr_item("10.5555/rev.20260001", title=f"Author response for {TITLE}", work_type="peer-review",
                     relation={"is-review-of": [{"id-type": "doi", "id": "10.1039/d1cb00085c"}]})
    oa = FakeOpenAlex({"10.5555/rev.20260001": oa_work("10.5555/rev.20260001",
                                                                  title=f"Author response for {TITLE}")})
    cr = FakeCrossref({"10.1039/d1cb00085c": paper, "10.5555/rev.20260001": review})
    res = _resolver(oa, cr).by_link("https://doi.org/10.5555/rev.20260001")
    assert res.cand.doi == "10.1039/d1cb00085c" and "followed from review" in res.note
    part = "10.1234/abcd.5678.t001"
    oa = FakeOpenAlex({part: oa_work(part, title="Table 1")})
    cr = FakeCrossref({"10.1234/abcd.5678": cr_item("10.1234/abcd.5678", title=TITLE),
                       part: cr_item(part, title="Table 1", work_type="component",
                                     relation={"is-part-of": [{"id-type": "doi", "id": "10.1234/abcd.5678"}]})})
    res = _resolver(oa, cr).by_link(f"https://doi.org/{part}")
    assert res.cand.doi == "10.1234/abcd.5678" and "parent of component" in res.note


def test_an_openalex_record_keeps_its_own_type_for_any_other_crossref_type():
    from zotwise.discovery.alerts.registry import Registry as Reg
    oa = FakeOpenAlex({"10.1016/j.x.2026.1": oa_work("10.1016/j.x.2026.1", title=TITLE, work_type="review")})
    cr = FakeCrossref({"10.1016/j.x.2026.1": cr_item("10.1016/j.x.2026.1", title=TITLE, work_type="journal-article")})
    reg = Reg(oa, cr)
    rec = reg.lookup("10.1016/j.x.2026.1")
    assert rec is not None and reg.with_crossref(rec).work_type == "review"


def test_a_crossref_preprint_record_takes_its_posted_date():
    from zotwise.discovery.alerts.registry import crossref_record
    item = {"DOI": "10.26434/chemrxiv-2024-x1", "title": [TITLE], "type": "posted-content",
            "posted": {"date-parts": [[2024, 3, 7]]}, "issued": {"date-parts": [[2025]]}}
    rec = crossref_record(item)
    assert rec is not None and rec.cand.is_preprint
    assert rec.cand.year == 2024 and rec.cand.pub_date == "2024-03-07"
    # An article keeps its issued date even when Crossref also gives a posted one.
    article = dict(item, type="journal-article")
    rec = crossref_record(article)
    assert rec is not None and not rec.cand.is_preprint and rec.cand.year == 2025
