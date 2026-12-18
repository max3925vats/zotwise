"""The s2_recs feed: request, mapping, run wiring, failure."""

import json
from datetime import datetime, timezone

import pytest

from zotwise.discovery import command
from zotwise.discovery.backfill import harvest as bh
from zotwise.discovery.feeds import BUILT, Clients, FeedResult, S2Stats, s2_recs_feed
from zotwise.discovery.feeds.s2_recs import NO_IDS_LINE, NO_KEY_LINE, RECS_FIELDS, RECS_URL, year_spread
from zotwise.discovery.records import from_semanticscholar
from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.worktypes import kept_type, s2_type
from zotwise.net.http import NetworkError

from discovery_fakes import FakeWeb
from s2_fakes import FakeS2, s2_paper
from test_discovery_run import LIBRARY, _crossref, _main, _no_waiting, _openalex, _setup  # noqa: F401

NOW = datetime(2026, 11, 29, 6, tzinfo=timezone.utc)
KNOWN = {f"10.5/lib{i}": f"P{i}" for i in range(6)}


@pytest.fixture
def conn(tmp_path):
    c = open_store(store_path(tmp_path))
    yield c
    c.close()


def _feed(conn, fake, items=LIBRARY, drop_types=False, keyless=True):
    result, stats = FeedResult("s2_recs", drop_types=drop_types), S2Stats()
    s2_recs_feed(Clients(None, None, None, fake), conn, items, NOW, result, stats, keyless)
    return result, stats


# The request

def test_one_recommendations_call_with_both_id_lists(conn):
    conn.execute("INSERT INTO candidates (cand_id, title, doi) VALUES (1, 'Ticked', '10.9/tick')")
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (1, 'neg', 1.0, 'tick', 't')")
    fake = FakeS2({**KNOWN, "10.9/tick": "PNEG"}, recs=[s2_paper("R1", "10.7/r1")])
    result, stats = _feed(conn, fake)
    [(url, params, body)] = fake.rec_calls()
    assert url == RECS_URL == "https://api.semanticscholar.org/recommendations/v1/papers/"
    assert params == {"limit": "500", "fields": RECS_FIELDS}
    assert RECS_FIELDS == "paperId,externalIds,title,abstract,venue,year,publicationDate,authors,publicationTypes,journal"
    assert body == {"positivePaperIds": [f"P{i}" for i in range(6)], "negativePaperIds": ["PNEG"]}
    assert result.requests == 2 and [d for _, d in result.records] == ["recs"]
    assert (stats.seeds_pos, stats.pos_with_id, stats.seeds_neg, stats.neg_with_id) == (6, 6, 1, 1)


def test_seeds_without_an_id_are_left_out_and_counted(conn):
    fake = FakeS2({"10.5/lib0": "P0"}, recs=[])
    _, stats = _feed(conn, fake)
    assert fake.rec_calls()[0][2]["positivePaperIds"] == ["P0"]
    assert (stats.seeds_pos, stats.pos_with_id) == (6, 1)


def test_no_seed_with_an_id_skips_with_one_line_not_an_error(conn):
    fake = FakeS2({}, recs=[s2_paper("R1", "10.7/r1")])
    result, stats = _feed(conn, fake, keyless=False)
    assert fake.rec_calls() == [] and result.records == [] and result.error is None
    assert stats.skipped and stats.lines(2026) == [f"{NO_IDS_LINE} (positive 6, negative 0)"]
    assert NO_IDS_LINE == "s2_recs: skipped, no positive seed with a Semantic Scholar ID"


def test_no_positive_seed_looks_up_no_negative_either(conn):
    conn.execute("INSERT INTO candidates (cand_id, title, doi) VALUES (1, 'Ticked', '10.9/tick')")
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (1, 'neg', 1.0, 'tick', 't')")
    fake = FakeS2({"10.9/tick": "PNEG"})
    result, stats = _feed(conn, fake, items=[], keyless=False)
    assert fake.calls == [] and result.requests == 0 and stats.skipped
    assert stats.lines(2026) == [f"{NO_IDS_LINE} (positive 0, negative 1)"]


def test_the_key_line_only_without_a_key(conn):
    _, keyless = _feed(conn, FakeS2(KNOWN), keyless=True)
    _, keyed = _feed(conn, FakeS2(KNOWN), keyless=False)
    assert NO_KEY_LINE in keyless.lines(2026) and NO_KEY_LINE not in keyed.lines(2026)
    assert NO_KEY_LINE == "s2_recs: no Semantic Scholar key: shared pool, add s2_api_key (setup 3)"


def test_years_spread():
    assert year_spread({"2026": 210, "2025": 160, "2024": 100, "2019": 30}, 2026) == \
        "years: 2026 210, 2025 160, 2024 and older 130"
    assert year_spread({"2027": 2, "none": 3}, 2026) == "years: after 2026 2, 2026 0, 2025 0, 2024 and older 0, no year 3"


# Mapping

def test_every_field_maps():
    paper = s2_paper("R1", "https://doi.org/10.7/ABC", title="  A   title ", abstract="An  abstract.",
                     venue="", journal={"name": "Biotech. Bioeng."}, year=2025, publicationDate="2025-03-04",
                     authors=[{"authorId": "1", "name": "Mary Jane Smith"}, {"authorId": None, "name": " "}],
                     publicationTypes=["Review", "JournalArticle"])
    c = from_semanticscholar(paper)
    assert c is not None
    assert (c.title, c.doi, c.abstract, c.abstract_source) == ("A title", "10.7/abc", "An abstract.",
                                                               "semanticscholar")
    assert (c.venue, c.year, c.pub_date, c.work_type, c.is_preprint) == ("Biotech. Bioeng.", 2025, "2025-03-04",
                                                                         "Review", False)
    assert c.authors == ({"family": "Smith", "given": "Mary Jane"},)
    assert from_semanticscholar({**paper, "venue": "J. Chrom. A"}).venue == "J. Chrom. A"
    bare = from_semanticscholar({**paper, "abstract": None, "journal": None, "venue": None})
    assert bare.abstract is None and bare.abstract_source is None and bare.venue is None


def test_no_title_is_none():
    assert from_semanticscholar(s2_paper("R1", "10.7/a", title=None)) is None
    assert from_semanticscholar(s2_paper("R1", None, title="  ")) is None


@pytest.mark.parametrize("types, stored, kept", [
    (["JournalArticle"], "JournalArticle", True), (["Review"], "Review", True),
    (["LettersAndComments"], "LettersAndComments", True), (["BookSection"], "BookSection", True),
    (["Dataset"], "Dataset", False), (["Editorial"], "Editorial", False), (["News"], "News", False),
    (["Conference"], "Conference", False), (["Book"], "Book", False),
    (["JournalArticle", "Editorial"], "Editorial", False),       # a dropped type wins, as Europe PMC's do
    (["CaseReport"], None, True), (["Study", "Review"], "Review", True), ([], None, True), (None, None, True)])
def test_publication_types(types, stored, kept):
    assert s2_type(types) == stored and kept_type(s2_type(types)) is kept


@pytest.mark.parametrize("ext, preprint", [
    ({"DOI": "10.64898/2026.01.01.123"}, True), ({"DOI": "10.26434/chemrxiv-2026-x"}, True),
    ({"DOI": "10.1101/gad.350000.124"}, False),     # the prefix Cold Spring Harbor's journals share with bioRxiv
    ({"DOI": "10.48550/arXiv.2601.00001"}, True),
    ({"DOI": "10.1016/j.chroma.2026.1", "ArXiv": "2601.00001"}, False), ({"DOI": "10.1016/x"}, False), ({}, False)])
def test_preprint_rules(ext, preprint):
    assert from_semanticscholar({**s2_paper("R1"), "externalIds": ext}).is_preprint is preprint


# With no DOI, a preprint is a paper with an arXiv ID and no PubMed ID, PMC ID or journal name.
@pytest.mark.parametrize("ext, journal, preprint", [
    ({"ArXiv": "2601.00001"}, None, True),
    ({"ArXiv": "2601.00001"}, {"name": ""}, True),
    ({"ArXiv": "2601.00001", "PubMed": "41000001"}, None, False),
    ({"ArXiv": "2601.00001", "PubMedCentral": "PMC1"}, None, False),
    ({"ArXiv": "2601.00001"}, {"name": "J. Chrom. A"}, False),
    ({"PubMed": "41000001"}, None, False)])
def test_preprint_without_a_doi(ext, journal, preprint):
    paper = {**s2_paper("R1"), "externalIds": ext, "journal": journal}
    assert from_semanticscholar(paper).is_preprint is preprint


def test_the_types_cut_drops_on_arrival_and_no_title_is_counted(conn):
    recs = [s2_paper("R1", "10.7/a"), s2_paper("R2", "10.7/b", publicationTypes=["Dataset"]),
            s2_paper("R3", None, title=None), s2_paper("R4", "10.7/c", year=None)]
    result, stats = _feed(conn, FakeS2(KNOWN, recs=recs), drop_types=True)
    assert [c.doi for c, _ in result.records] == ["10.7/a", "10.7/c"]
    assert (result.dropped_type, stats.returned, stats.no_title) == (1, 4, 1)
    assert stats.years == {"2026": 2, "none": 1}


# The run

def _s2_run(tmp_path, monkeypatch, fake, feeds="journal,s2_recs"):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex})
    cfg = _setup(tmp_path, monkeypatch, web)
    monkeypatch.setattr(command, "s2_client", lambda key: fake)
    code, text = _main(["run", "--collect-only", "--feeds", feeds, "--since", "2026-11-14"])
    return cfg, code, text, web


def test_a_dry_run_stores_recommendations_beside_the_other_feeds(tmp_path, monkeypatch):
    recs = [s2_paper("R1", "10.6/new", title="Seen by journal too"), s2_paper("R2", "10.5/lib2", title="Library"),
            s2_paper("R3", "10.7/fresh", title="Only from S2", abstract="Words.")]
    cfg, code, text, web = _s2_run(tmp_path, monkeypatch, FakeS2(KNOWN, recs=recs))
    assert code == 0, text
    assert all("semanticscholar" not in url for url, _ in web.requests)   # only the fake client saw S2
    lines = text.splitlines()
    assert lines[0].endswith("feeds journal, s2_recs")
    assert ("s2_recs: seeds positive 6 (0 saves, 6 library; 6 with an ID), negative 0 (0 with an ID); "
            "ID lookups 6 in 1 requests") in lines
    assert "s2_recs: 3 recommendations; years: 2026 3, 2025 0, 2024 and older 0" in lines
    assert NO_KEY_LINE in lines
    rows = {ln.split()[0]: ln.split()[1:] for ln in lines if len(ln.split()) == 8 and ln.split()[1].isdigit()}
    assert rows["s2_recs"][:4] == ["2", "3", "2", "1"]      # requests, items, new (journal had 10.6/new), in library
    conn = open_store(store_path(cfg.data_dir))
    feeds_of = {r[0]: sorted(f for f in r[1].split(",")) for r in conn.execute(
        "SELECT c.doi, GROUP_CONCAT(s.feed) FROM sightings s JOIN candidates c USING (cand_id) GROUP BY c.doi")}
    assert feeds_of["10.6/new"] == ["journal", "s2_recs"]
    assert feeds_of["10.7/fresh"] == ["s2_recs"]
    fresh = conn.execute("SELECT abstract_source, in_library FROM candidates WHERE doi = '10.7/fresh'").fetchone()
    assert tuple(fresh) == ("semanticscholar", 0)
    assert conn.execute("SELECT in_library FROM candidates WHERE doi = '10.5/lib2'").fetchone()[0] == 1
    assert conn.execute("SELECT detail FROM sightings WHERE feed = 's2_recs' LIMIT 1").fetchone()[0] == "recs"
    counts = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])
    assert counts["s2_recs"]["returned"] == 3 and counts["s2_recs"]["keyless"] is True
    assert conn.execute("SELECT COUNT(*) FROM s2_ids WHERE paper_id IS NOT NULL").fetchone()[0] == 6
    conn.close()


def test_a_semantic_scholar_failure_fails_this_feed_only(tmp_path, monkeypatch):
    fake = FakeS2(KNOWN, fail={"/recommendations/": NetworkError("HTTP 503 from https://api.semanticscholar.org/"
                                                                 "recommendations/v1/papers/ after 5 tries")})
    cfg, code, text, _ = _s2_run(tmp_path, monkeypatch, fake)
    assert code == 0        # the other feeds finished: a partial run
    assert any(ln.startswith("s2_recs failed: HTTP 503") for ln in text.splitlines())
    assert NO_KEY_LINE in text.splitlines()
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "partial: s2_recs"
    assert conn.execute("SELECT COUNT(*) FROM sightings WHERE feed = 'journal'").fetchone()[0] == 3
    # The ID lookups made before the failure are kept, so the next run does not ask again.
    assert conn.execute("SELECT COUNT(*) FROM s2_ids").fetchone()[0] == 6
    conn.close()


def test_a_wrong_id_form_fails_the_feed_loudly(tmp_path, monkeypatch):
    lib = [{"item_key": f"K{i}", "title": f"P{i}", "doi": f"10.5/x{i}"} for i in range(25)]
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex})
    _setup(tmp_path, monkeypatch, web, items=lib)
    monkeypatch.setattr(command, "s2_client", lambda key: FakeS2({}))
    code, text = _main(["run", "--collect-only", "--feeds", "s2_recs"])
    assert code == 1
    assert ("s2_recs failed: Semantic Scholar knew none of 25 seed DOIs; the DOI: id form may have changed"
            in text.splitlines())


def test_plan_shows_the_feed_and_sends_nothing(tmp_path, monkeypatch, verbose):
    web = FakeWeb({})
    cfg = _setup(tmp_path, monkeypatch, web)
    monkeypatch.setattr(command, "s2_client", lambda key: pytest.fail("a plan builds no client"))
    code, text = _main(["run", "--plan", "--feeds", "s2_recs"])
    assert code == 0 and web.requests == []
    lines = [ln.strip() for ln in text.splitlines()]
    assert "s2_recs: 2 requests (Semantic Scholar, no paging)" in lines
    assert "seeds: positive 6 (0 saves, 6 library), negative 0; 6 seed DOIs to look up first" in lines
    assert any(ln.startswith("POST https://api.semanticscholar.org/graph/v1/paper/batch?fields=paperId") for ln in lines)
    assert any(ln.startswith(f"POST {RECS_URL}?limit=500&fields=") for ln in lines)
    assert not store_path(cfg.data_dir).exists()


# Weekly only

def test_s2_recs_is_built_after_the_other_feeds_and_never_in_the_backfill():
    assert BUILT[BUILT.index("s2_recs") + 1:] == ("citation", "s2_similar", "keyword")
    assert bh.FEEDS == ("journal", "author", "topic", "europepmc", "preprint")
    assert bh.choose_feeds(None) == list(bh.FEEDS)
    with pytest.raises(bh.BackfillError, match="s2_recs has no backfill"):
        bh.choose_feeds("journal,s2_recs")
