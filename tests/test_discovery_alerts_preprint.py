"""A preprint swapped for its published version, each source in turn, on recorded responses. No network."""

from zotwise.discovery.alerts.match import TitleRule
from zotwise.discovery.alerts.preprint import PreprintFinder, parse_arxiv
from zotwise.discovery.alerts.registry import Registry
from zotwise.discovery.alerts.resolve import Resolver

from alert_fakes import FakeCrossref, FakeJson, FakeOpenAlex, arxiv_feed, cr_item, datacite_body, oa_work

TITLE = "Learning contact maps for antibody chromatography"
ARXIV = "10.48550/arxiv.2109.01278"
PUBLISHED = "10.1021/acs.jcim.2c00001"


def _resolver(oa=None, cr=None, dc=None, arxiv=None, biorxiv=None):
    reg = Registry(oa or FakeOpenAlex(), cr or FakeCrossref(), dc)
    return Resolver(reg, TitleRule(), None, PreprintFinder(reg, TitleRule(), arxiv, biorxiv))


def _published_oa():
    return FakeOpenAlex({PUBLISHED: oa_work(PUBLISHED, title=TITLE)})


def test_arxiv_gives_the_published_doi_in_one_batched_request():
    dc = FakeJson({f"https://api.datacite.org/dois/{ARXIV}": datacite_body(ARXIV, TITLE, "Preprint")})
    arxiv = FakeJson({"https://export.arxiv.org/api/query": arxiv_feed({"2109.01278": PUBLISHED, "2109.09999": None})})
    r = _resolver(_published_oa(), dc=dc, arxiv=arxiv)
    r.preprints.prefetch_arxiv([ARXIV, "10.48550/arxiv.2109.09999"])
    res = r.finish(r.by_link("https://arxiv.org/abs/2109.01278v2"))
    assert res.cand.doi == PUBLISHED and res.preprint_doi == ARXIV and res.resolved_from == ARXIV
    assert "published version from arxiv" in res.note
    assert len(arxiv.calls) == 1 and arxiv.calls[0][1]["id_list"] == "2109.01278,2109.09999"


def test_biorxiv_api_gives_the_published_doi():
    pre = "10.1101/2021.07.13.452154"
    oa = FakeOpenAlex({pre: oa_work(pre, title=TITLE, work_type="preprint"), PUBLISHED: oa_work(PUBLISHED, title=TITLE)})
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [
        {"version": "1", "published": "NA"}, {"version": "2", "published": PUBLISHED}]}})
    r = _resolver(oa, biorxiv=biorxiv)
    res = r.finish(r.by_link("https://www.biorxiv.org/content/10.1101/2021.07.13.452154v1"))
    assert res.cand.doi == PUBLISHED and "from biorxiv" in res.note


def test_crossref_relation_gives_the_published_doi():
    pre = "10.26434/chemrxiv-2021-abc12-v2"
    cr = FakeCrossref({pre: cr_item(pre, title=TITLE, work_type="posted-content",
                                    relation={"is-preprint-of": [{"id-type": "doi", "id": PUBLISHED}]})})
    r = _resolver(_published_oa(), cr)
    res = r.finish(r.by_link(f"https://chemrxiv.org/engage/chemrxiv/article-details/x?doi={pre}"))
    assert res.cand.doi == PUBLISHED and "from crossref relation" in res.note


def test_an_openalex_journal_location_gives_the_published_doi():
    pre = "10.21203/rs.3.rs-72626/v1"
    loc = [{"source": {"type": "journal"}, "landing_page_url": f"https://doi.org/{PUBLISHED}"}]
    oa = FakeOpenAlex({pre: oa_work(pre, title=TITLE, work_type="preprint", locations=loc),
                       PUBLISHED: oa_work(PUBLISHED, title=TITLE)})
    r = _resolver(oa)
    res = r.finish(r.by_link("https://www.researchsquare.com/article/rs-72626/v1"))
    assert res.cand.doi == PUBLISHED and "from openalex location" in res.note


def test_a_journal_only_title_search_gives_the_published_doi_when_author_and_year_agree():
    pre = "10.20944/preprints202311.0729.v1"
    searched = []

    def search(q, p):
        searched.append(p.get("filter"))
        return [cr_item("10.1/older", title=TITLE, year=2020), cr_item(PUBLISHED, title=TITLE, year=2024)]

    cr = FakeCrossref({pre: cr_item(pre, title=TITLE, work_type="posted-content", year=2023)}, search=search)
    r = _resolver(_published_oa(), cr)
    res = r.finish(r.by_link("https://www.preprints.org/manuscript/202311.0729/v1"))
    assert res.cand.doi == PUBLISHED and "from title search" in res.note
    assert searched == ["type:journal-article"]


def test_a_retracted_published_version_is_not_taken():
    pre = "10.26434/chemrxiv-2021-abc12-v1"
    cr = FakeCrossref({pre: cr_item(pre, title=TITLE, work_type="posted-content",
                                    relation={"is-preprint-of": [{"id-type": "doi", "id": PUBLISHED}]})})
    oa = FakeOpenAlex({PUBLISHED: oa_work(PUBLISHED, title=TITLE, retracted=True)})
    r = _resolver(oa, cr)
    res = r.finish(r.by_link(f"https://chemrxiv.org/x?doi={pre}"))
    assert res.cand.doi == pre and res.preprint_doi is None


def test_none_found_keeps_the_preprint_and_chemrxiv_versions_collapse_to_the_latest():
    base = "10.26434/chemrxiv-2021-abc12"
    cr = FakeCrossref({f"{base}-v{n}": cr_item(f"{base}-v{n}", title=TITLE, work_type="posted-content") for n in (1, 2, 3)})
    r = _resolver(cr=cr)
    res = r.finish(r.by_link(f"https://chemrxiv.org/x?doi={base}-v1"))
    assert res.cand.doi == f"{base}-v3" and res.preprint_doi is None and "latest preprint version" in res.note


def test_parse_arxiv_reads_ids_without_versions():
    assert parse_arxiv(arxiv_feed({"2109.01278": PUBLISHED, "2109.0001": None})) == {"2109.01278": PUBLISHED}
    assert parse_arxiv("not xml") == {}


def test_arxiv_down_leaves_the_listing_for_the_next_pass():
    import pytest
    from zotwise.net.http import NetworkError
    dc = FakeJson({f"https://api.datacite.org/dois/{ARXIV}": datacite_body(ARXIV, TITLE, "Preprint")})
    arxiv = FakeJson(fail=True)
    r = _resolver(_published_oa(), dc=dc, arxiv=arxiv)
    res = r.by_link("https://arxiv.org/abs/2109.01278v2")
    with pytest.raises(NetworkError):
        r.finish(res)


def test_a_withdrawn_later_version_is_not_taken():
    base = "10.26434/chemrxiv-2021-abc12"
    items = {f"{base}-v1": cr_item(f"{base}-v1", title=TITLE, work_type="posted-content"),
             f"{base}-v2": cr_item(f"{base}-v2", title=TITLE, work_type="posted-content",
                                   **{"updated-by": [{"DOI": "10.26434/w", "type": "withdrawal"}]})}
    r = _resolver(cr=FakeCrossref(items))
    res = r.finish(r.by_link(f"https://chemrxiv.org/x?doi={base}-v1"))
    assert res.cand.doi == f"{base}-v1"


def test_arxiv_refusing_turns_its_step_off_and_the_other_sources_still_run():
    pre = "10.48550/arxiv.2109.01278"
    loc = [{"source": {"type": "journal"}, "landing_page_url": f"https://doi.org/{PUBLISHED}"}]
    oa = FakeOpenAlex({pre: oa_work(pre, title=TITLE, work_type="preprint", locations=loc),
                       PUBLISHED: oa_work(PUBLISHED, title=TITLE)})
    arxiv = FakeJson({"https://export.arxiv.org/api/query": 403})
    r = _resolver(oa, arxiv=arxiv)
    r.preprints.prefetch_arxiv([pre])
    res = r.finish(r.by_link("https://arxiv.org/abs/2109.01278"))
    assert res.cand.doi == PUBLISHED and "from openalex location" in res.note
    assert r.preprints.arxiv_refused and len(arxiv.calls) == 1


def test_the_crossref_select_asks_only_fields_crossref_offers_for_searches():
    from zotwise.discovery.alerts.registry import CROSSREF_SELECT
    # Crossref's answer to an unknown select (2026-12-02) lists these as the valid ones for /works.
    valid = set("""abstract URL resource member posted score created degree update-policy short-title license ISSN
        container-title issued update-to issue prefix approved indexed article-number clinical-trial-number accepted
        author group-title DOI is-referenced-by-count updated-by event chair standards-body original-title funder
        translator published archive published-print alternative-id subject subtitle published-online
        publisher-location content-domain reference title link type publisher volume references-count ISBN issn-type
        assertion deposited page contributor content-created short-container-title relation editor""".split())
    assert set(CROSSREF_SELECT.split(",")) <= valid


def test_the_new_biorxiv_prefix_asks_the_details_endpoint_and_na_is_none():
    pre = "10.64898/2026.07.20.739027"
    oa = FakeOpenAlex({pre: oa_work(pre, title=TITLE, work_type="preprint")})
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [{"published": "NA"}]}})
    r = _resolver(oa, biorxiv=biorxiv)
    res = r.finish(r.by_link("https://www.biorxiv.org/content/10.64898/2026.07.20.739027v1"))
    assert res.cand.doi == pre and res.preprint_doi is None
    assert biorxiv.calls[0][0] == f"https://api.biorxiv.org/details/biorxiv/{pre}"


def test_arxiv_throttling_rests_its_step_leaves_the_listing_for_later_and_never_stops_the_pass():
    import pytest

    from zotwise.discovery.alerts.preprint import ARXIV_PAUSE_S
    from zotwise.net.http import NetworkError
    now = [0.0]
    arxiv = FakeJson(fail=True)                       # 429s after its retries: an outage
    r = _resolver(arxiv=arxiv)
    r.preprints.clock = lambda: now[0]
    for _ in range(5):                                # more than the registry's outages-in-a-row stop
        r.preprints.prefetch_arxiv([f"10.48550/arxiv.2109.0{_}000"])
    assert len(arxiv.calls) == 1                      # resting: no further arXiv request
    with pytest.raises(NetworkError):                 # the listing waits for the next pass, uncached
        r.preprints._from_arxiv(ARXIV)
    now[0] += ARXIV_PAUSE_S + 1
    arxiv.fail = False
    arxiv.answers = {"https://export.arxiv.org/api/query": arxiv_feed({"2109.01278": PUBLISHED})}
    assert r.preprints._from_arxiv(ARXIV) == PUBLISHED
    assert len(arxiv.calls) == 2
