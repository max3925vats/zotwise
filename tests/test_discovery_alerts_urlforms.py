"""Alert links read without the network: ignored kinds, printed DOIs cleaned and trimmed, identifiers converted.
Every URL here is one form taken from the alert store (real links, no personal data)."""

import pytest

from zotwise.discovery.alerts.urlforms import (DOI, PII, PMCID, PMID, PPR, PREPRINTS, RS, clean_doi, ignored_kind,
                                                leads)


def _first(url):
    got = leads(url)
    assert got, url
    return got[0]


@pytest.mark.parametrize("url, kind", [
    ("https://patents.google.com/patent/US20200056102A1/en", "patent"),
    ("http://www.freepatentsonline.com/y2019/0247509.html", "patent"),
    ("https://patentimages.storage.googleapis.com/a1/b2/US123.pdf", "patent"),
    ("https://meetings.aps.org/Meeting/MAR19/Session/H57.2", "conference abstract"),
    ("http://meetings-archive.aps.org/Meeting/MAR20/Session/S20.12", "conference abstract"),
    ("https://aiche.confex.com/aiche/2026/prelim.cgi/Paper/745834", "conference abstract"),
    ("https://sciforum.net/paper/view/12069", "conference abstract"),
    ("http://search.proquest.com/openview/70ba0ff5/1?pq-origsite=gscholar&cbl=18750&diss=y", "thesis"),
    ("https://www.diva-portal.org/smash/get/diva2:1568095/FULLTEXT01.pdf", "thesis"),
    ("https://books.google.com/books?hl=en&id=NRlEEQAAQBAJ&pg=PA82", None),       # the title search finds its chapter
    ("https://books.google.de/books?id=x", None),
    ("https://openreview.net/forum?id=NkLAjIzwei", "openreview"),
    ("http://search.proquest.com/openview/e7ab5acb/1?pq-origsite=gscholar&cbl=54977", None),     # a journal paper
    ("https://www.nature.com/articles/s41586-021-03819-2", None),
    (None, None),
])
def test_ignored_kinds(url, kind):
    assert ignored_kind(url) == kind


@pytest.mark.parametrize("raw, tries", [
    ("10.1093/nar/gkab434/6290544", ("10.1093/nar/gkab434/6290544", "10.1093/nar/gkab434", "10.1093/nar")),
    ("10.1042/bcj20210267/913295/bcj-2021-0267", ("10.1042/bcj20210267/913295/bcj-2021-0267",
                                                  "10.1042/bcj20210267/913295", "10.1042/bcj20210267")),
    ("10.1088/1674-1056/abff21/meta", ("10.1088/1674-1056/abff21", "10.1088/1674-1056")),
    ("10.1515/tsd-2023-2540/html", ("10.1515/tsd-2023-2540",)),
    ("10.1016/j.jbc.2021.100718/attachment/a027a1e3/mmc1.pdf", ("10.1016/j.jbc.2021.100718",)),
    ("10.1021/acs.iecr.1c99999?download=true", ("10.1021/acs.iecr.1c99999",)),
    ("10.1002/prot.26000/full", ("10.1002/prot.26000",)),
    ("10.1007/s00000-021-1.pdf", ("10.1007/s00000-021-1",)),
    ("10.1371%2Fjournal.pone.0123456", ("10.1371/journal.pone.0123456",)),
    ("10.1234/a/b/c/d/e", ("10.1234/a/b/c/d/e", "10.1234/a/b/c/d", "10.1234/a/b/c", "10.1234/a/b")),
])
def test_a_printed_doi_is_cleaned_then_trimmed(raw, tries):
    assert clean_doi(raw) == tries


@pytest.mark.parametrize("url, kind, value", [
    ("https://academic.oup.com/mbe/advance-article-pdf/doi/10.1093/molbev/msab071/36600591/msab071.pdf", DOI,
     "10.1093/molbev/msab071"),
    ("https://www.jbc.org/cms/10.1016/j.jbc.2021.100718/attachment/a027a1e3-a884-431d/mmc1.pdf", DOI,
     "10.1016/j.jbc.2021.100718"),
    ("https://www.nature.com/articles/s42003-026-10948-9_reference.pdf", DOI, "10.1038/s42003-026-10948-9"),
    ("https://www.biorxiv.org/content/biorxiv/early/2021/07/13/2021.07.13.452154/DC1/embed/media-1.pdf?download=true",
     DOI, "10.1101/2021.07.13.452154"),
    ("https://www.biorxiv.org/content/biorxiv/early/2018/12/21/503698/DC1/embed/media-1.pdf?download=true", DOI,
     "10.1101/503698"),
    ("https://www.medrxiv.org/content/medrxiv/early/2021/06/01/2021.05.30.21258081.full.pdf", DOI,
     "10.1101/2021.05.30.21258081"),
    ("https://arxiv.org/abs/2109.01278v2", DOI, "10.48550/arxiv.2109.01278"),
    ("https://ui.adsabs.harvard.edu/abs/2025arXiv250922430S/abstract", DOI, "10.48550/arxiv.2509.22430"),
    ("https://pubs.rsc.org/en/content/articlelanding/2021/cb/d1cb00085c", DOI, "10.1039/d1cb00085c"),
    ("https://pubs.rsc.org/en/content/articlepdf/2022/dt/d2dt02450k", DOI, "10.1039/d2dt02450k"),
    ("https://www.hindawi.com/journals/bmri/2021/9965906/", DOI, "10.1155/2021/9965906"),
    ("http://downloads.hindawi.com/journals/jchem/2018/4173479.pdf", DOI, "10.1155/2018/4173479"),
    ("http://www.pnas.org/content/early/2018/11/21/1816267115.short", DOI, "10.1073/pnas.1816267115"),
    ("https://www.pnas.org/content/118/10/e2016752118", DOI, "10.1073/pnas.2016752118"),
    ("https://advances.sciencemag.org/content/advances/5/8/eaax5560.full.pdf", DOI, "10.1126/sciadv.eaax5560"),
    ("https://advances.sciencemag.org/content/7/9/eabd3440", DOI, "10.1126/sciadv.eabd3440"),
    ("https://www.sciencedirect.com/science/article/pii/S2666952821000522", PII, "S2666952821000522"),
    ("https://www.sciencedirect.com/science/article/abs/pii/S000326702100185X?via%3Dihub", PII, "S000326702100185X"),
    ("https://www.cell.com/biophysj/pdf/S0006-3495(22)02070-7.pdf", PII, "S0006349522020707"),
    ("https://pubmed.ncbi.nlm.nih.gov/42844911/", PMID, "42844911"),
    ("https://europepmc.org/article/med/37610054", PMID, "37610054"),
    ("http://europepmc.org/abstract/med/29431451", PMID, "29431451"),
    ("https://www.ncbi.nlm.nih.gov/pmc/articles/PMC10005774/", PMCID, "PMC10005774"),
    ("https://pmc.ncbi.nlm.nih.gov/articles/PMC13088270/", PMCID, "PMC13088270"),
    ("https://europepmc.org/article/pmc/pmc12934704", PMCID, "PMC12934704"),
    ("https://europepmc.org/article/ppr/ppr206468", PPR, "PPR206468"),
    ("https://www.researchsquare.com/article/rs-72626/latest.pdf", RS, "10.21203/rs.3.rs-72626"),
    ("https://www.preprints.org/manuscript/201812.0346/download/final_file", PREPRINTS, "10.20944/preprints201812.0346"),
])
def test_each_url_form_gives_its_identifier(url, kind, value):
    lead = _first(url)
    assert lead.kind == kind
    if kind == DOI:
        assert value in lead.tries
    else:
        assert lead.value == value


def test_a_versioned_preprint_link_names_its_version():
    assert _first("https://www.researchsquare.com/article/rs-2970802/v2").tries == ("10.21203/rs.3.rs-2970802/v2",)
    assert _first("https://www.preprints.org/manuscript/202311.0729/v3").tries == ("10.20944/preprints202311.0729.v3",)


def test_a_printed_rsc_doi_and_its_id_are_one_lead_each_and_the_printed_one_first():
    got = leads("https://pubs.rsc.org/en/content/articlehtml/2021/cb/d1cb00085c?doi=10.1039/d1cb00085c")
    assert got[0].printed and got[0].tries[0] == "10.1039/d1cb00085c"


def test_no_identifier():
    assert leads("https://example.org/paper/123") == []
    assert leads(None) == []


def test_a_bare_dated_biorxiv_id_tries_its_dates_prefix_first():
    old = "https://www.biorxiv.org/content/biorxiv/early/2025/11/29/2025.11.29.123456.full.pdf"
    new = "https://www.biorxiv.org/content/biorxiv/early/2026/09/17/2026.09.14.751635.full.pdf"
    named = "https://www.biorxiv.org/content/10.1101/2026.01.30.702845v1"
    assert _first(old).tries == ("10.1101/2025.11.29.123456", "10.64898/2025.11.29.123456")
    assert _first(new).tries == ("10.64898/2026.09.14.751635", "10.1101/2026.09.14.751635")
    assert _first(named).tries[0] == "10.1101/2026.01.30.702845"          # a prefix in the link is believed
