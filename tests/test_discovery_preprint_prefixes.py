"""One list of preprint DOI prefixes, read by every place that decides from a DOI whether a paper is a preprint.

bioRxiv and medRxiv register DOIs from 2025-11-30 under 10.64898 (older ones stay under 10.1101), so a list that
only knows 10.1101 calls every new bioRxiv paper a journal article. Each list used to be typed out separately, and
they drifted; these tests pin the new prefix everywhere and keep the lists from being typed out again.

Cold Spring Harbor's journals (Genome Research, Genes & Development, ...) share 10.1101 with bioRxiv, so a 10.1101
DOI is a preprint when Crossref's type for it is posted-content. With no Crossref type (Semantic Scholar,
findpapers), bioRxiv's own DOI shape says so: a dated 10.1101/YYYY.MM.DD.NNNNNN or a bare number; a journal's DOI
(10.1101/gr., 10.1101/gad., ...) does not.
"""

from zotwise.discovery import published, records
from zotwise.discovery.feeds import preprint as preprint_feed
from zotwise.discovery.records import from_semanticscholar
from zotwise.discovery.alerts.registry import Record
from zotwise.discovery.store import Candidate
from zotwise.discovery.worktypes import (PREPRINT_DOI_PREFIXES, RXIV_DOI_PREFIXES, SHARED_RXIV_PREFIX,
                                         findpapers_type, preprint_doi)

from s2_fakes import s2_paper

NEW_RXIV = "10.64898/2026.01.05.700001"
OLD_RXIV = "10.1101/2025.11.20.600001"
CSH_JOURNAL = "10.1101/gr.278000.123"          # Genome Research


def test_shared_list_knows_both_rxiv_prefixes_and_only_the_new_one_alone_says_preprint():
    assert {"10.1101/", "10.64898/"} <= set(RXIV_DOI_PREFIXES)
    assert SHARED_RXIV_PREFIX == "10.1101/" and "10.64898/" in PREPRINT_DOI_PREFIXES
    assert SHARED_RXIV_PREFIX not in PREPRINT_DOI_PREFIXES
    assert not any(p.startswith(SHARED_RXIV_PREFIX) for p in published.PREPRINT_PREFIXES)


BARE_RXIV = "10.1101/123456"


def test_a_10_1101_doi_is_a_preprint_by_crossrefs_type_else_by_biorxivs_shape():
    assert preprint_doi(NEW_RXIV) and preprint_doi(OLD_RXIV, "posted-content")
    assert not preprint_doi(CSH_JOURNAL, "journal-article") and not preprint_doi(OLD_RXIV, "journal-article")
    # No Crossref type known: the DOI's shape decides.
    assert preprint_doi(OLD_RXIV) and preprint_doi(BARE_RXIV)
    for journal in (CSH_JOURNAL, "10.1101/gad.350000.122", "10.1101/cshperspect.a041000", "10.1101/lm.053000.121",
                    "10.1101/2025.11.20", "10.1101/2025.11.20.600001.x"):
        assert not preprint_doi(journal), journal


def test_semantic_scholar_record_is_preprint_by_prefix_or_biorxiv_shape():
    assert from_semanticscholar(s2_paper("R1", doi=NEW_RXIV)).is_preprint is True
    assert from_semanticscholar(s2_paper("R1", doi=OLD_RXIV)).is_preprint is True
    # Semantic Scholar gives no Crossref type; a Cold Spring Harbor journal's DOI has not bioRxiv's shape.
    assert from_semanticscholar(s2_paper("R1", doi=CSH_JOURNAL)).is_preprint is False


def test_findpapers_type_is_preprint_by_prefix_or_biorxiv_shape():
    assert findpapers_type("article", {"semanticscholar"}, NEW_RXIV) == ("preprint", True)
    assert findpapers_type("article", {"semanticscholar"}, BARE_RXIV) == ("preprint", True)
    assert findpapers_type("article", {"semanticscholar"}, CSH_JOURNAL) == ("article", False)


def test_the_stored_10_1101_flags_are_recomputed_once_on_open(tmp_path):
    from zotwise.discovery.store import open_store, store_path
    path = store_path(tmp_path)
    conn = open_store(path)
    rows = [("S2 bioRxiv paper", OLD_RXIV, None, 0), ("Bare bioRxiv number", BARE_RXIV, None, None),
            ("CSH journal flagged by the old prefix rule", CSH_JOURNAL, "journal-article", 1),
            ("CSH journal posted", "10.1101/gad.1", "posted-content", 1),
            ("Never flagged journal", "10.1101/gr.2", None, None),
            ("Other prefix", "10.1016/j.x.1", None, 0)]
    for title, doi, wtype, flag in rows:
        conn.execute("INSERT INTO candidates (title, doi, work_type, is_preprint, first_seen, last_seen, in_library) "
                     "VALUES (?,?,?,?,'t','t',0)", (title, doi, wtype, flag))
    # A store at schema 15, the version before the step that recomputes the flags (later steps leave them).
    conn.execute("PRAGMA user_version = 15")
    conn.commit()
    conn.close()
    conn = open_store(path)
    got = {r["doi"]: r["is_preprint"] for r in conn.execute("SELECT doi, is_preprint FROM candidates")}
    assert got == {OLD_RXIV: 1, BARE_RXIV: 1, CSH_JOURNAL: 0, "10.1101/gad.1": 1, "10.1101/gr.2": None,
                   "10.1016/j.x.1": 0}
    # Once: a flag set by hand after the step stays.
    conn.execute("UPDATE candidates SET is_preprint = 0 WHERE doi = ?", (OLD_RXIV,))
    conn.commit()
    conn.close()
    conn = open_store(path)
    assert conn.execute("SELECT is_preprint FROM candidates WHERE doi = ?", (OLD_RXIV,)).fetchone()[0] == 0


def test_the_published_version_finder_reads_crossrefs_type_for_10_1101():
    def rec(doi, work_type):
        return Record(Candidate("T", doi=doi), "crossref", work_type)
    assert not published.is_preprint(rec(CSH_JOURNAL, "journal-article"))
    assert published.is_preprint(rec(OLD_RXIV, "posted-content"))
    assert published.is_preprint(rec(NEW_RXIV, "journal-article"))


def test_the_preprint_lookups_select_a_10_1101_candidate_only_as_posted_content(tmp_path):
    from zotwise.discovery.preprints import catchup_due
    from zotwise.discovery.store import open_store, store_path, upsert
    from datetime import datetime, timezone
    conn = open_store(store_path(tmp_path))
    now = datetime(2026, 12, 14, tzinfo=timezone.utc)
    journal = upsert(conn, Candidate("CSH journal paper", doi=CSH_JOURNAL, work_type="journal-article",
                                     authors=({"family": "Lee"},)), "journal", "x", "r1", now)
    posted = upsert(conn, Candidate("Old bioRxiv paper", doi=OLD_RXIV, work_type="posted-content",
                                    authors=({"family": "Lee"},)), "preprint", "x", "r1", now)
    conn.execute("UPDATE candidates SET in_library = 1")      # library preprints are looked up whatever the score
    conn.commit()
    got = {int(r["cand_id"]) for r in catchup_due(conn)}
    assert posted in got and journal not in got


def test_journal_doi_still_not_preprint():
    assert from_semanticscholar(s2_paper("R1", doi="10.1016/j.chroma.2026.1")).is_preprint is False
    assert findpapers_type("article", {"semanticscholar"}, "10.1016/j.chroma.2026.1") == ("article", False)


def test_modules_read_the_shared_list():
    # The record builders and the published-version finder take the list itself (or extend it), so a prefix added
    # once reaches all of them.
    assert not hasattr(records, "S2_PREPRINT_PREFIXES")
    assert published.RXIV_PREFIXES is RXIV_DOI_PREFIXES
    assert published.PREPRINT_PREFIXES[:len(PREPRINT_DOI_PREFIXES)] == PREPRINT_DOI_PREFIXES
    assert len(set(published.PREPRINT_PREFIXES)) == len(published.PREPRINT_PREFIXES)


def test_preprint_feed_prefixes_are_in_the_shared_list():
    # The feed asks Crossref per server, so it keeps its own (prefix, server) pairs; every prefix it asks must still
    # be one the classifiers call a preprint, the shared one through Crossref's posted-content type, which the feed
    # asks for.
    assert {f"{p}/" for p, _server in preprint_feed.PREFIXES} <= set(PREPRINT_DOI_PREFIXES) | {SHARED_RXIV_PREFIX}


def test_the_location_finder_refuses_a_biorxiv_shaped_doi_from_a_journal_location():
    # OpenAlex may type bioRxiv's own source as a journal; a preprint DOI there is not the published version, while
    # a Cold Spring Harbor journal's 10.1101 DOI is.
    def located(*dois):
        locs = tuple({"source": {"type": "journal"}, "landing_page_url": f"https://doi.org/{d}"} for d in dois)
        return Record(Candidate("T", doi="10.48550/arxiv.2601.00001"), "openalex", "preprint", locations=locs)
    assert published.PreprintFinder._from_locations(located(OLD_RXIV)) is None
    assert published.PreprintFinder._from_locations(located(BARE_RXIV)) is None
    assert published.PreprintFinder._from_locations(located(OLD_RXIV, CSH_JOURNAL)) == CSH_JOURNAL
