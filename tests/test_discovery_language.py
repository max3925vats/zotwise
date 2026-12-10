"""The language cut: the `language` column and its
migration, enrichment and OpenAlex feeds storing it, `enrich --refresh language` against a fake OpenAlex, the cut
itself and its `discovery cuts` line. No network: every OpenAlex answer is a recorded-style fake."""

import io
import sqlite3
import urllib.parse
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from zotwise.config import DISCOVERY_CUTS, load_config
from zotwise.discovery import command
from zotwise.discovery import prefilter as pf
from zotwise.discovery.cuts import LANGUAGE, excluded, removal_sets
from zotwise.discovery.enrich import SELECT as ENRICH_SELECT
from zotwise.discovery.feeds.author import OPENALEX_SELECT
from zotwise.discovery.records import from_openalex, language_code
from zotwise.discovery.store import SCHEMA, Candidate, open_store, store_path, upsert
from zotwise.net.services import openalex_client

from discovery_fakes import KEY, FakeWeb, openalex_page, openalex_work
from related_fakes import FakeFactory
from test_config import _write as write_config
from test_discovery_prefilter import LIBRARY, _cfg, _no_waiting  # noqa: F401  (autouse fixture)
from test_discovery_prefilter import _store as _prefilter_store
from test_discovery_run import _main, _setup

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)


def _add(conn, doi, title="A candidate", language=None, in_library=False):
    cand = Candidate(title, doi=doi, abstract="Kept as it was.", abstract_source="crossref",
                     authors=({"family": "Lee"},), language=language)
    cand_id = upsert(conn, cand, "journal", "0021-9673", "r", NOW, set())
    if in_library:
        conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (cand_id,))
    conn.commit()
    return cand_id


def _rows(cfg):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    conn.row_factory = sqlite3.Row
    try:
        return {r["doi"]: dict(r) for r in conn.execute("SELECT * FROM candidates")}
    finally:
        conn.close()


# Config, the column and its migration

def test_language_is_a_cut_and_off_by_default(tmp_path):
    assert DISCOVERY_CUTS[4] == LANGUAGE == "language"
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    assert load_config(write_config(tmp_path, base)).discovery_cuts == ()
    assert load_config(write_config(tmp_path, base + 'discovery_cuts = ["language"]\n')).discovery_cuts == \
        ("language",)


def test_migration_adds_the_language_column_and_keeps_rows(tmp_path):
    path = store_path(tmp_path)
    path.parent.mkdir(parents=True)
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for table, col in (("candidates", "title_key TEXT"), ("candidates", "library_cites INTEGER"),
                       ("candidates", "enriched_at TEXT"), ("candidates", "primary_topic_id TEXT"),
                       ("library_topics", "openalex_id TEXT"), ("topic_lists", "rule INTEGER")):
        old.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    old.execute("INSERT INTO candidates (cand_id, doi, title, in_library) VALUES (1, '10.1/old', 'Old', 0)")
    old.execute("PRAGMA user_version = 3")
    old.commit()
    # Before migration the cut reads the store as knowing no language: nothing removed.
    assert removal_sets(old, tmp_path, {LANGUAGE}).removed[LANGUAGE] == set()
    old.close()
    conn = open_store(path)
    assert "language" in {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}
    assert conn.execute("SELECT title, language FROM candidates").fetchone()[:] == ("Old", None)
    conn.close()


@pytest.mark.parametrize("raw, code", [("en", "en"), ("RU", "ru"), (" zh ", "zh"), (None, None), ("", None),
                                       (7, None)])
def test_language_code(raw, code):
    assert language_code(raw) == code


# Storing it: OpenAlex feeds and enrichment

def test_openalex_feeds_ask_for_language_and_store_it(tmp_path):
    assert "language" in OPENALEX_SELECT.split(",")
    work = openalex_work("W5", "10.6/ru")
    work["language"] = "ru"
    cand = from_openalex(work)
    assert cand.language == "ru"
    conn = open_store(store_path(tmp_path))
    upsert(conn, cand, "topic", "T7", "r", NOW, set())
    assert conn.execute("SELECT language FROM candidates").fetchone()[0] == "ru"
    # A later sighting never overwrites a stored language.
    upsert(conn, Candidate(cand.title, doi="10.6/ru", language="en"), "journal", "x", "r", NOW, set())
    assert conn.execute("SELECT language FROM candidates").fetchone()[0] == "ru"
    conn.close()


def _enrich_oa(path, params):
    """OpenAlex list endpoint: 10.6/ru is Russian, 10.6/en English, 10.6/none has no language."""
    assert params["select"] == ENRICH_SELECT
    langs = {"10.6/ru": "ru", "10.6/en": "en", "10.6/none": None}
    works = []
    for doi in params["filter"][len("doi:"):].split("|"):
        if doi in langs:
            work = openalex_work("W" + doi.rsplit("/", 1)[1], doi)
            work["language"] = langs[doi]
            works.append(work)
    return openalex_page(works)


def test_enrichment_stores_language_and_the_cut_then_keeps_it_from_scoring(tmp_path, monkeypatch):
    assert "language" in ENRICH_SELECT.split(",")
    cfg = replace(_cfg(tmp_path), discovery_cuts=(LANGUAGE,))
    conn = _prefilter_store(cfg)
    ids = {doi: _add(conn, doi, title=f"Candidate {doi}") for doi in ("10.6/ru", "10.6/en", "10.6/none")}
    web = FakeWeb({"api.openalex.org": _enrich_oa})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    stats = pf.score_candidates(cfg, conn, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    langs = {r[0]: r[1] for r in conn.execute("SELECT doi, language FROM candidates")}
    assert langs == {"10.6/ru": "ru", "10.6/en": "en", "10.6/none": None}
    # The language learnt at enrichment takes the Russian paper out in the same run; no language is kept.
    assert stats.removal.removed[LANGUAGE] == {ids["10.6/ru"]}
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")}
    assert scored == {ids["10.6/en"], ids["10.6/none"]}
    conn.close()


# The cut

def test_cut_drops_non_english_keeps_english_and_unknown_and_is_off_by_default(tmp_path):
    conn = open_store(store_path(tmp_path))
    ids = {name: _add(conn, f"10.6/{name}", title=f"Paper {name}", language=lang)
           for name, lang in (("en", "en"), ("ru", "ru"), ("zh", "zh"), ("es", "es"), ("none", None))}
    _add(conn, "10.6/lib-ru", title="Library paper", language="ru", in_library=True)
    removal = removal_sets(conn, tmp_path, {LANGUAGE})
    assert removal.removed[LANGUAGE] == {ids["ru"], ids["zh"], ids["es"]}
    # What triage and scoring skip is excluded() over the cuts that are on: nothing while the cut is off.
    assert excluded(conn, tmp_path, set()).union(DISCOVERY_CUTS) == set()
    assert excluded(conn, tmp_path, {"types"}).removed.get(LANGUAGE) is None
    assert excluded(conn, tmp_path, {LANGUAGE}).union({LANGUAGE}) == {ids["ru"], ids["zh"], ids["es"]}
    conn.close()


def test_cuts_report_has_a_language_line(tmp_path, monkeypatch, verbose):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    for name, lang in (("en", "en"), ("ru", "ru"), ("zh", "zh"), ("none", None), ("none2", None)):
        _add(conn, f"10.6/{name}", title=f"Paper {name}", language=lang)
    conn.close()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network"))
    for cuts, line in (((), "language: off, would remove 2; 2 candidates have no language stored (kept)"),
                       ((LANGUAGE,), "language: on, removes 2; 2 candidates have no language stored (kept)")):
        monkeypatch.setattr(command, "load_config", lambda c=replace(cfg, discovery_cuts=cuts): c)
        out = io.StringIO()
        assert command.discovery_main(["cuts"], out, FakeFactory()) == 0
        lines = out.getvalue().splitlines()
        at = lines.index(line)
        assert lines[at + 1] == "  by feed: journal 2"
        assert lines[at + 2] == "  the 2 highest scoring (score, title | venue | work type):"
        assert sorted(ln.split()[2] for ln in lines[at + 3:at + 5]) == ["ru", "zh"]


# `discovery enrich --refresh language`

def _languages(known):
    """OpenAlex list endpoint for the refresh: each asked DOI in `known` comes back with its language."""
    def route(path, params):
        assert params["select"] == "id,doi,language"
        dois = params["filter"][len("doi:"):].split("|")
        assert len(dois) <= 50
        works = []
        for doi in dois:
            if doi in known:
                work = openalex_work("W" + urllib.parse.quote(doi.rsplit("/", 1)[1]), doi)
                work["language"] = known[doi]
                works.append(work)
        return openalex_page(works)
    return route


def test_refresh_language_fills_only_missing_ones_and_changes_nothing_else(tmp_path, monkeypatch):
    web = FakeWeb({"api.openalex.org": _languages({"10.6/a": "de", "10.6/none": None, "10.6/lib": "fr"})})
    cfg = _setup(tmp_path, monkeypatch, web)
    conn = open_store(store_path(cfg.data_dir))
    for doi in ("10.6/a", "10.6/unknown", "10.6/none"):
        _add(conn, doi)
    _add(conn, "10.6/lib", in_library=True)
    _add(conn, "10.6/has", language="en")
    _add(conn, None, title="No DOI at all")
    conn.close()
    before = _rows(cfg)

    code, text = _main(["enrich", "--refresh", "language"])
    assert code == 0, text
    assert "discovery enrich --refresh language: 3 candidates with a DOI and no language" in text
    assert "requests 1, filled 1, unknown to OpenAlex 1, no language in OpenAlex 1, failed (still due) 0" in text
    asked = web.params_of("api.openalex.org")[0]["filter"][len("doi:"):].split("|")
    assert sorted(asked) == ["10.6/a", "10.6/none", "10.6/unknown"]
    after = _rows(cfg)
    assert after["10.6/a"]["language"] == "de"
    assert after["10.6/has"]["language"] == "en" and after["10.6/lib"]["language"] is None
    for doi, row in before.items():
        assert {k: v for k, v in after[doi].items() if k != "language"} == \
            {k: v for k, v in row.items() if k != "language"}
    assert all(KEY not in u for u, _ in web.requests) and KEY not in text


def test_refresh_language_asks_in_50_doi_calls(tmp_path, monkeypatch):
    dois = [f"10.7/{i}" for i in range(120)]
    web = FakeWeb({"api.openalex.org": _languages({d: "en" for d in dois})})
    cfg = _setup(tmp_path, monkeypatch, web)
    conn = open_store(store_path(cfg.data_dir))
    for doi in dois:
        _add(conn, doi)
    conn.close()
    code, text = _main(["enrich", "--refresh", "language"])
    assert code == 0, text
    sizes = [len(p["filter"][len("doi:"):].split("|")) for p in web.params_of("api.openalex.org")]
    assert sizes == [50, 50, 20] and "requests 3, filled 120," in text
    # Nothing is due on a second pass, so nothing is sent.
    web.requests.clear()
    code, text = _main(["enrich", "--refresh", "language"])
    assert code == 0 and web.requests == [] and "0 candidates with a DOI and no language" in text
