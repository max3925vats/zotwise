"""The not-a-paper check: each title pattern on a real title from the candidates store and on a near miss that
must stay a paper; the type reasons; the `notices` cut and its lines in `discovery cuts`; and the alert resolver
ignoring paratext and unfollowed notices while still following a correction to its paper. No network."""

import io
import urllib.request
from dataclasses import replace

import pytest

from zotwise.config import DISCOVERY_CUTS
from zotwise.discovery import command
from zotwise.discovery.alerts.match import IGNORED, TitleRule
from zotwise.discovery.alerts.preprint import PreprintFinder
from zotwise.discovery.alerts.registry import Registry
from zotwise.discovery.alerts.resolve import Resolver
from zotwise.discovery.cuts import NOTICES, removal_sets
from zotwise.discovery.notpaper import NOTICE, PARATEXT, TITLE_PATTERNS, TYPE, not_a_paper
from zotwise.discovery.store import open_store, store_path

from alert_fakes import FakeCrossref, FakeOpenAlex, cr_item, oa_work
from related_fakes import FakeFactory
from test_discovery_cuts import _put, _retired_store

# (pattern, a title it catches, a near miss that must stay a paper). The caught titles are from the candidates
# store or the alert listings on 2026-12-08, except for the patterns that matched nothing there (masthead alone,
# graphical contents, author guidelines, instructions for authors, call for papers, the two reviewer
# acknowledgements): those titles are made up in the publishers' usual form. Near misses are paper titles of the
# same shape.
CASES = [
    (r"^(correction|corrigendum|erratum|addendum)( to\b|:|$)",
     "Corrigendum to “MiR-143 enhances the antitumor activity of shikonin by targeting BAG3 expression in human "
     "glioblastoma stem cells”", "Correction of motion artefacts in cardiac magnetic resonance imaging"),
    (r"^(correction|erratum) for [^,]{1,60}( et al\.| and [^,]+),",
     "Correction for Ge et al., Empirical validation of race-neutral normative brain morphometry models",
     "Correction for attenuation in estimates of genetic correlation"),
    (r"^(author|publisher)('s)? correction\b",
     "Author Correction: SLAMF6 as a drug-targetable suppressor of T cell immunity against cancer",
     "Author correctness judgements in peer review"),
    (r"^retraction( of\b| note\b| notice\b|:|$)",
     "Retraction Note: Pullout performance of innovative polymer vertical anchor plates in layered soils",
     "Retractions of old papers are on the rise: when should bad science be culled?"),
    (r"^(retracted|withdrawn|withdrawal( notice)?):",
     "RETRACTED: Articles from the Special Issue “Renewable Energy Systems Flexibility for Water Desalination”",
     "Withdrawal of life-sustaining treatment in the intensive care unit"),
    (r"^(editorial )?expression of concern( for\b| to\b|:|$)",
     "Expression of Concern: Increased scalability and sequencing quality of an epigenetic age prediction assay",
     "Expression of concern-related genes in anxious adolescents"),
    (r"^notice of (retraction|concern|withdrawal)",
     "Notice of Withdrawal: The β = d/(d+1) law of the Axiomatica Universalis (Beyer 2026 series)",
     "Noticing of errors in automated chromatography logs"),
    (r"^editorial note:",
     "Editorial Note: Dexamethasone alleviates tumor-associated brain damage and angiogenesis",
     "Editorial notes on a decade of protein design"),
    (r"^issue (information|publication information|editorial masthead)",
     "Issue Publication Information", "Issue-specific attention in legislative agendas"),
    (r"^masthead\b", "Masthead", "Mastheads of the early modern press"),
    (r"^((front|back|inside front|inside back) )?cover( image| picture| feature| art)?(:|$)",
     "Inside back cover", "Cover crops reduce nitrate leaching in maize systems"),
    (r"^(table of )?contents( list| continued)?$", "Contents list", "Contents of the vacuole in yeast"),
    (r"^graphical contents", "Graphical contents list", "Graphical models for contents analysis"),
    (r"^editorial board", "Editorial Board", "Editorial: Protein engineering for bioprocessing"),
    (r"^(author|authors) guidelines", "Author Guidelines", "Author attribution in multi-site studies"),
    (r"^(instructions|guide|information) for authors", "Instructions for Authors",
     "Information foraging in literature search"),
    (r"^call for papers", "Call for Papers: Special issue on downstream processing",
     "Calling variants from long reads"),
    (r"^(acknowledg(e)?ment|thanks) to (the )?reviewers", "Acknowledgment to Reviewers of Membranes in 2025",
     "Acknowledging uncertainty in membrane fouling models"),
    (r"^reviewer acknowledg", "Reviewer acknowledgement 2025", "Reviewer agreement in grant panels"),
    (r"^in this issue$", "In This Issue", "In this issue of protein stability, the role of salt"),
    (r"^poster\b", "Poster: Stony_Brook LightSwitch",
     "Posterior predictive checks for gravitational-wave populations: limitations and improvements"),
    (r"^supplement(ary)? (material|materials|information)$", "Supplementary material",
     "Supplementary feeding of CHO cells in fed-batch culture"),
]


def test_every_pattern_has_a_case():
    assert sorted(p for p, _, _ in CASES) == sorted(p.pattern for _, p in TITLE_PATTERNS)


@pytest.mark.parametrize("pattern,real,near", CASES, ids=[c[0][:40] for c in CASES])
def test_each_pattern_catches_its_real_title_and_not_its_near_miss(pattern, real, near):
    compiled = next(p for _, p in TITLE_PATTERNS if p.pattern == pattern)
    folded = " ".join(real.split()).casefold()
    assert compiled.search(folded), real
    assert not_a_paper(real, "journal-article") in (NOTICE, PARATEXT)
    assert not_a_paper(near, "journal-article") is None, near


def test_titles_are_trimmed_and_case_folded():
    assert not_a_paper("   FRONT   COVER  ", "journal-article") == PARATEXT
    assert not_a_paper("Correction", None) == NOTICE
    assert not_a_paper("", "article") is None and not_a_paper(None, None) is None


def test_type_reasons():
    assert not_a_paper("A paper", "erratum") == NOTICE
    assert not_a_paper("A paper", "retraction") == NOTICE
    assert not_a_paper("A paper", "withdrawal") == NOTICE
    assert not_a_paper("A paper", "dataset") == TYPE
    assert not_a_paper("A paper", "editorial", "europepmc") == TYPE
    # Book chapters stay kept on every feed.
    assert not_a_paper("A chapter on resins", "book-chapter") is None
    assert not_a_paper("A paper", None) is None


# The notices cut

def test_notices_cut_removes_not_papers_outside_the_library(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    cover = _put(conn, "Front cover", [("journal", "0021-9673")])
    notice = _put(conn, "Retraction: A study of resins", [("topic", "T1")])
    owned = _put(conn, "Correction: An owned paper", [("journal", "0021-9673")])
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (owned,))
    paper = _put(conn, "Cover crops and soil carbon", [("journal", "0021-9673")])
    conn.commit()
    removal = removal_sets(conn, cfg.data_dir, {NOTICES})
    assert cover in removal.removed[NOTICES] and notice in removal.removed[NOTICES]
    assert owned not in removal.removed[NOTICES] and paper not in removal.removed[NOTICES]
    assert removal.reasons[cover] == PARATEXT and removal.reasons[notice] == NOTICE
    assert "notices" in DISCOVERY_CUTS


def test_cuts_report_counts_the_notices_cut_per_feed_and_per_reason(tmp_path, monkeypatch, verbose):
    cfg, conn, ids = _retired_store(tmp_path)
    _put(conn, "Front cover", [("journal", "0021-9673")])
    _put(conn, "Editorial Board", [("journal", "0021-9673")])
    _put(conn, "Retraction: A study of resins", [("topic", "T1")])
    conn.close()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network"))
    monkeypatch.setattr(command, "load_config", lambda: replace(cfg))
    out = io.StringIO()
    assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
    lines = out.getvalue().splitlines()
    head = next(i for i, ln in enumerate(lines) if ln.startswith("notices: off, would remove "))
    # The store's one dataset counts as a type the cut removes too.
    assert lines[head] == "notices: off, would remove 4"
    assert lines[head + 1] == "  by feed: journal 2, topic 2"
    top = lines[head + 3:head + 7]
    assert len(top) == 4 and any("Front cover" in ln for ln in top)
    assert lines[head + 7:head + 10] == ["  notice: 1", "  paratext: 2", "  type: 1"]
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == len(ids) + 3


# The alert resolver

TITLE = "Hydrophobic interaction chromatography of bispecific antibodies"


def _resolver(oa=None, cr=None):
    reg = Registry(oa or FakeOpenAlex(), cr or FakeCrossref(), None, None)
    return Resolver(reg, TitleRule(), None, PreprintFinder(reg, TitleRule()))


def test_a_listing_resolving_to_paratext_is_ignored_with_its_reason():
    cr = FakeCrossref({"10.1002/cbic.202400999": cr_item("10.1002/cbic.202400999", title="Front Cover")})
    res = _resolver(cr=cr).by_link("https://doi.org/10.1002/cbic.202400999")
    assert res.match == IGNORED and res.note == "not a paper: paratext" and res.cand is None
    assert res.resolved_from == "10.1002/cbic.202400999"


def test_a_notice_with_no_paper_found_is_ignored_and_a_titled_notice_without_a_link_too():
    oa = FakeOpenAlex({"10.1021/acs.est.1c09999": oa_work("10.1021/acs.est.1c09999", title=f"Correction to {TITLE}",
                                                          work_type="erratum")})
    cr = FakeCrossref({"10.1021/acs.est.1c09999": cr_item("10.1021/acs.est.1c09999", title=f"Correction to {TITLE}")})
    res = _resolver(oa, cr).by_link("https://pubs.acs.org/doi/10.1021/acs.est.1c09999")
    assert res.match == IGNORED and res.note == "not a paper: notice"
    # Typed as an article with no `update-to`: nothing to follow, so the title says what it is.
    cr2 = FakeCrossref({"10.1038/s41467-026-1": cr_item("10.1038/s41467-026-1", title=f"Author Correction: {TITLE}")})
    res = _resolver(cr=cr2).by_link("https://doi.org/10.1038/s41467-026-1")
    assert res.match == IGNORED and res.note == "not a paper: notice"


def test_a_correction_with_a_paper_is_still_followed():
    paper = cr_item("10.1021/acs.est.1c00001", title=TITLE)
    notice = cr_item("10.1021/acs.est.1c09999", title=f"Correction to {TITLE}",
                     **{"update-to": [{"DOI": "10.1021/acs.est.1c00001", "type": "correction"}]})
    cr = FakeCrossref({"10.1021/acs.est.1c00001": paper, "10.1021/acs.est.1c09999": notice})
    res = _resolver(cr=cr).by_link("https://pubs.acs.org/doi/10.1021/acs.est.1c09999")
    assert res.cand.doi == "10.1021/acs.est.1c00001" and "followed from notice" in res.note
