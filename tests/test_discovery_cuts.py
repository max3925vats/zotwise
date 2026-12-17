"""The staged cuts: config, work types, feed parameters, retired and
main topic removal, the store migration and `discovery cuts`."""

import io
import json
import sqlite3
import urllib.request
from dataclasses import replace
from datetime import datetime, timezone

import pytest

from zotwise.config import ConfigError, load_config
from zotwise.discovery import command, status
from zotwise.discovery import bars
from zotwise.discovery import prefilter as pf
from zotwise.discovery.cuts import removal_sets
from zotwise.discovery.feeds import FeedResult, author_feed, journal_feed, topic_feed
from zotwise.discovery.lists import Author
from zotwise.discovery.records import from_europepmc
from zotwise.discovery.store import SCHEMA, Candidate, open_store, store_path, upsert
from zotwise.discovery.worktypes import (CROSSREF_JOURNAL_TYPE_FILTER, KEPT, OPENALEX_TYPE_FILTER, europepmc_type,
                                          kept_type)

from discovery_fakes import KEY, FakeWeb, crossref_page, europepmc_result, openalex_page, openalex_work
from test_config import _write as write_config
from test_discovery_feeds import JCA, WINDOW, _clients, _no_waiting  # noqa: F401  (autouse fixture)
from test_discovery_lists import _write as write_lists
from test_discovery_prefilter import LIBRARY, _cfg
from related_fakes import FakeFactory

NOW = datetime(2026, 11, 22, 6, tzinfo=timezone.utc)


# Config

def test_discovery_cuts_config(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    assert load_config(write_config(tmp_path, base)).discovery_cuts == ()
    cfg = load_config(write_config(tmp_path, base + 'discovery_cuts = ["types", "centered", "types"]\n'))
    assert cfg.discovery_cuts == ("types", "centered")
    with pytest.raises(ConfigError, match="discovery_cuts: unknown cut 'type'"):
        load_config(write_config(tmp_path, base + 'discovery_cuts = ["type"]\n'))
    with pytest.raises(ConfigError, match="discovery_cuts must be a list"):
        load_config(write_config(tmp_path, base + 'discovery_cuts = "types"\n'))


# Work types

@pytest.mark.parametrize("work_type", ["journal-article", "Journal-Article", "posted-content", "article", "REVIEW",
                                       "letter", "preprint", "research-article", "Journal Article", "Review",
                                       "Systematic Review", "review-article", "book-chapter", "Book-Chapter",
                                       None, ""])
def test_kept_types_every_source_any_case(work_type):
    assert kept_type(work_type)


@pytest.mark.parametrize("work_type", ["dataset", "component", "peer-review", "erratum", "editorial", "paratext",
                                       "book", "monograph", "edited-book", "reference-book", "proceedings-article", "dissertation", "Editorial",
                                       "Published Erratum", "something-new"])
def test_other_and_unknown_types_are_dropped(work_type):
    assert not kept_type(work_type)


@pytest.mark.parametrize("source, chapter, books", [
    ("crossref", "book-chapter", ("book", "monograph", "edited-book", "reference-book")),
    ("openalex", "book-chapter", ("book",))])
def test_chapters_kept_and_books_dropped_per_source(source, chapter, books):
    # Methods volumes (chapters) are papers in the library's field; whole books are not candidates.
    assert chapter in KEPT[source] and kept_type(chapter)
    assert not any(b in KEPT[source] or kept_type(b) for b in books)


def test_openalex_type_filter_asks_for_chapters():
    assert OPENALEX_TYPE_FILTER == "type:article|book-chapter|letter|preprint|review"
    assert CROSSREF_JOURNAL_TYPE_FILTER == "type:journal-article"


def test_europepmc_type_prefers_a_not_a_paper_type():
    assert europepmc_type(["Journal Article", "Editorial"]) == "Editorial"
    assert europepmc_type(["Research Support, Non-U.S. Gov't", "Journal Article"]) == "Journal Article"
    assert europepmc_type(["Research Support, Non-U.S. Gov't"]) == "Research Support, Non-U.S. Gov't"
    assert europepmc_type([]) is None
    record = europepmc_result("10.1/e")
    record["pubTypeList"] = {"pubType": ["Journal Article", "Published Erratum"]}
    assert from_europepmc(record).work_type == "Published Erratum"


# Feed parameters

def _oa_route(works):
    return lambda path, params: openalex_page(works)


def test_feed_params_unchanged_with_the_cuts_off(monkeypatch):
    web = FakeWeb({"api.crossref.org": lambda p, q: crossref_page([], None), "api.openalex.org": _oa_route([])})
    clients = _clients(monkeypatch, web)
    journal_feed(WINDOW, clients, [JCA], FeedResult("journal"))
    topic_feed(WINDOW, clients, ["T1"], FeedResult("topic"))
    author_feed(WINDOW, clients, [Author("A", ("A7",), "Sam")], FeedResult("author"))
    assert web.params_of("api.crossref.org")[0]["filter"] == "issn:0021-9673,issn:1873-3778,from-created-date:2026-11-07"
    oa = web.params_of("api.openalex.org")
    assert oa[0]["filter"] == "topics.id:T1,from_publication_date:2026-11-07"
    assert oa[1]["filter"] == "authorships.author.id:A7,from_publication_date:2026-11-07"


def test_feed_params_and_drops_with_types_and_primary_topic_on(monkeypatch):
    on_topic = openalex_work("W1", "10.1/a", topics=("T2", "T1"))
    on_topic["primary_topic"] = {"id": "https://openalex.org/T1"}
    dataset = openalex_work("W2", "10.1/d", topics=("T1",))
    dataset["type"] = "dataset"
    crossref = [{"DOI": "10.1/j", "title": ["A paper"], "type": "journal-article"},
                {"DOI": "10.1/c", "title": ["A component"], "type": "component"},
                {"DOI": "10.1/ch", "title": ["HIC of ADCs"], "type": "book-chapter"},
                {"DOI": "10.1/bk", "title": ["A whole book"], "type": "book"}]
    web = FakeWeb({"api.crossref.org": lambda p, q: crossref_page(crossref, None),
                   "api.openalex.org": _oa_route([on_topic, dataset])})
    clients = _clients(monkeypatch, web)
    journal, topic = FeedResult("journal", drop_types=True), FeedResult("topic", drop_types=True)
    journal_feed(WINDOW, clients, [JCA], journal, types_cut=True)
    topic_feed(WINDOW, clients, ["T1", "T2"], topic, types_cut=True, primary=True)
    author_feed(WINDOW, clients, [Author("A", ("A7",), "Sam")], FeedResult("author", drop_types=True), True)
    assert web.params_of("api.crossref.org")[0]["filter"].endswith(",from-created-date:2026-11-07,type:journal-article")
    oa = web.params_of("api.openalex.org")
    assert oa[0]["filter"] == ("primary_topic.id:T1|T2,from_publication_date:2026-11-07,"
                               "type:article|book-chapter|letter|preprint|review")
    assert oa[1]["filter"].endswith(",type:article|book-chapter|letter|preprint|review")
    assert "primary_topic" in oa[0]["select"].split(",")
    # Whatever the source sends anyway is dropped on arrival and counted.
    assert [c.doi for c, _ in journal.records] == ["10.1/j", "10.1/ch"] and journal.dropped_type == 2
    assert [(c.doi, d, c.primary_topic) for c, d in topic.records] == [("10.1/a", "T1", "T1")]
    assert topic.dropped_type == 1
    assert all(KEY not in u for u, _ in web.requests)


# Retired and main topic

def _topic_list(conn, kept, dropped=()):
    topics = [{"id": t, "name": t, "papers": 5, "works_365": 100, "ratio": 50.0, "kept": True} for t in kept]
    topics += [{"id": t, "name": t, "papers": 5, "works_365": 10**6, "ratio": 0.01, "kept": False} for t in dropped]
    conn.execute("INSERT INTO topic_lists (computed_at, library_size, topics, rule) VALUES (?,?,?,2)",
                 (NOW.isoformat(), len(LIBRARY), json.dumps(topics)))
    conn.commit()


def _put(conn, title, sightings, work_type="journal-article", primary=None, doi=None):
    cand_id = None
    for feed, detail in sightings:
        cand_id = upsert(conn, Candidate(title, doi=doi, work_type=work_type, primary_topic=primary,
                                         authors=({"family": "Lee"},)), feed, detail, "r", NOW)
    return cand_id


def _retired_store(tmp_path):
    cfg = _cfg(tmp_path)
    write_lists(cfg.data_dir / "discovery")
    conn = open_store(store_path(cfg.data_dir))
    _topic_list(conn, ["T1"], ["T9"])
    ids = {
        "dropped_topic": _put(conn, "Only a dropped topic", [("topic", "T9")], primary="T9"),
        "dropped_topic_and_journal": _put(conn, "Dropped topic and a followed journal",
                                          [("topic", "T9"), ("journal", "0021-9673")]),
        "second_issn": _put(conn, "Journal by its second ISSN", [("journal", "1873-3778")]),
        "disabled_journal": _put(conn, "A disabled journal", [("journal", "1089-5639")]),
        "removed_author": _put(conn, "A removed author", [("author", "Somebody Gone")]),
        "unconfirmed_author": _put(conn, "An unconfirmed author", [("author", "Someone Proposed")]),
        "followed_author": _put(conn, "A followed author", [("author", "Gianna Varetto")]),
        "removed_query": _put(conn, "A removed query", [("europepmc", "old query")]),
        "preprint": _put(conn, "A preprint", [("preprint", "10.26434")], work_type="posted-content"),
        "kept_topic_other_primary": _put(conn, "Followed topic, other main topic", [("topic", "T1")], primary="T5"),
        "kept_topic_unknown_primary": _put(conn, "Followed topic, main topic unknown", [("topic", "T1")]),
        "kept_topic_primary": _put(conn, "Followed main topic", [("topic", "T1")], primary="T1"),
        "dataset": _put(conn, "A dataset", [("topic", "T1")], work_type="dataset", primary="T1"),
    }
    return cfg, conn, ids


def test_retired_and_primary_topic_and_types_removal(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    got = removal_sets(conn, cfg.data_dir, {"types", "retired", "primary_topic"})
    name = {v: k for k, v in ids.items()}
    assert {name[i] for i in got.removed["retired"]} == {"dropped_topic", "disabled_journal", "removed_author",
                                                         "unconfirmed_author", "removed_query"}
    assert {name[i] for i in got.removed["primary_topic"]} == {"dropped_topic", "kept_topic_other_primary"}
    assert {name[i] for i in got.unknown_primary} == {"kept_topic_unknown_primary"}
    assert {name[i] for i in got.removed["types"]} == {"dataset"}
    # A later sighting from a followed source brings a retired candidate back: nothing is stored.
    _put(conn, "Only a dropped topic", [("journal", "0021-9673")])
    assert ids["dropped_topic"] not in removal_sets(conn, cfg.data_dir, {"retired"}).removed["retired"]


def test_no_topic_list_retires_no_topic_sighting(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    conn.execute("DELETE FROM topic_lists")
    got = removal_sets(conn, cfg.data_dir, {"retired", "primary_topic"})
    assert ids["dropped_topic"] not in got.removed["retired"] and got.removed["primary_topic"] == set()
    assert any("no topic list" in n for n in got.notes)


def test_removed_candidates_are_neither_enriched_nor_scored(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    on = replace(cfg, discovery_cuts=("types", "retired"))
    stats = pf.score_candidates(on, conn, LIBRARY, None, NOW, FakeFactory())
    scored = {r[0] for r in conn.execute("SELECT cand_id FROM scores")}
    assert ids["dataset"] not in scored and ids["disabled_journal"] not in scored
    assert ids["followed_author"] in scored and stats.scored == len(scored)
    assert pf.summary_lines(stats)[0] == "Cuts on: types (removes 1), retired (removes 5)"
    # Off again, the same version scores them: nothing about them was thrown away.
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    assert stats.scored == 6 and pf.summary_lines(stats)[0] == "Cuts on: none"


# Store migration

def test_migration_from_a_version_3_store(tmp_path):
    path = store_path(tmp_path)
    path.parent.mkdir(parents=True)
    old = sqlite3.connect(path)
    old.executescript(SCHEMA)
    for table, col in (("candidates", "title_key TEXT"), ("candidates", "library_cites INTEGER"),
                       ("candidates", "enriched_at TEXT"), ("library_topics", "openalex_id TEXT"),
                       ("topic_lists", "rule INTEGER")):
        old.execute(f"ALTER TABLE {table} ADD COLUMN {col}")
    old.execute("INSERT INTO candidates (cand_id, title, work_type, in_library) VALUES (1, 'Old', 'dataset', 0)")
    old.execute("INSERT INTO bars (model_version, kind, bar_title_abstract, bar_title_only, n_title_abstract, "
                "n_title_only, computed_at) VALUES ('cold-2026-11-22-abcd1234', 'cold', 0.9, 0.8, 4, 6, 't')")
    old.execute("PRAGMA user_version = 3")
    old.commit()
    old.close()
    conn = open_store(path)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(candidates)")}
    assert "primary_topic_id" in cols
    assert {"mean_title_abstract", "mean_title_only", "mean_cands_title_abstract", "mean_cands_title_only"} <= \
        {r[1] for r in conn.execute("PRAGMA table_info(bars)")}
    bar = bars.current_bar(conn)
    assert bar.model_version == "cold-2026-11-22-abcd1234" and bar.mean_title_abstract is None
    assert not bar.centered and bar.means is None
    assert conn.execute("SELECT title, work_type FROM candidates").fetchone()[:] == ("Old", "dataset")


# `discovery cuts`

def _cuts_main(cfg, monkeypatch, argv=("cuts",)):
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    code = command.discovery_main(list(argv), out, FakeFactory())
    return code, out.getvalue()


def test_cuts_report_off_and_on(tmp_path, monkeypatch, verbose):
    cfg, conn, ids = _retired_store(tmp_path)
    # 24 more datasets on a followed journal, so the top 20 list is cut at 20; all scored with the cuts off.
    for i in range(24):
        _put(conn, f"Dataset number {i} of protein chromatography" + " resin" * i, [("journal", "0021-9673")],
             work_type="Dataset")
    pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    scores_before = conn.execute("SELECT COUNT(*), MAX(rowid) FROM scores").fetchone()
    conn.close()
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("no network"))
    code, text = _cuts_main(replace(cfg, discovery_cuts=("types",)), monkeypatch)
    assert code == 0, text
    lines = text.splitlines()
    assert lines[:3] == ["discovery cuts: from the stored candidates; nothing is changed", "Cuts on: types",
                         f"Candidates not in the library: {len(ids) + 24}"]
    types = lines.index("types: on, removes 25")
    assert lines[types + 1] == "  by feed: journal 24, topic 1"
    assert lines[types + 2] == "  the 20 highest scoring (score, title | venue | work type):"
    top = lines[types + 3:types + 23]
    scores = [float(ln.split()[0]) for ln in top]
    assert scores == sorted(scores, reverse=True) and all(ln.endswith(" | Dataset") or ln.endswith(" | dataset")
                                                          for ln in top)
    assert lines[types + 23].startswith("retired: off, would remove 5")
    assert any(ln.startswith("primary_topic: off, would remove 2; 1 candidates seen only by the topic feed have no "
                             "primary topic stored yet") for ln in lines)
    assert any(ln.startswith("centered: off, would remove ") and "above the raw bar" in ln for ln in lines)
    assert KEY not in text
    # Nothing was written: no bar for the centered version, no new scores.
    check = open_store(store_path(cfg.data_dir))
    assert not any("-c" in r[0][-10:] for r in check.execute("SELECT model_version FROM bars"))
    assert tuple(check.execute("SELECT COUNT(*), MAX(rowid) FROM scores").fetchone()) == tuple(scores_before)


def test_status_lists_the_cuts_that_are_on_and_counts_retired(tmp_path, monkeypatch):
    cfg, conn, ids = _retired_store(tmp_path)
    conn.close()
    on = replace(cfg, discovery_cuts=("retired", "types"))
    monkeypatch.setattr(command, "load_config", lambda: on)
    out = io.StringIO()
    assert command.discovery_main(["status"], out) == 0
    lines = out.getvalue().splitlines()
    assert "Cuts on: types, retired" in lines
    assert "  removed (no longer scored or triaged): retired 5, types 1; 6 in all" in lines


# topic_exclude

def test_topic_exclude_config_default_and_forms(tmp_path):
    base = 'vault_root = "v"\ndata_dir = "d"\n'
    assert load_config(write_config(tmp_path, base)).topic_exclude == ("T10799", "T13141")
    cfg = load_config(write_config(tmp_path, base + 'topic_exclude = ["https://openalex.org/T1", "T2", "T1"]\n'))
    assert cfg.topic_exclude == ("T1", "T2")
    assert load_config(write_config(tmp_path, base + "topic_exclude = []\n")).topic_exclude == ()
    with pytest.raises(ConfigError, match="topic_exclude: 'data viz' is not an OpenAlex topic ID"):
        load_config(write_config(tmp_path, base + 'topic_exclude = ["data viz"]\n'))


def test_an_excluded_kept_topic_retires_its_only_sighted_candidates(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    name = {v: k for k, v in ids.items()}
    before = removal_sets(conn, cfg.data_dir, {"retired"})
    got = removal_sets(conn, cfg.data_dir, {"retired"}, frozenset({"T1"}))
    only_t1 = {"kept_topic_other_primary", "kept_topic_unknown_primary", "kept_topic_primary", "dataset"}
    assert {name[i] for i in got.removed["retired"] - before.removed["retired"]} == only_t1
    assert {name[i] for i in got.by_exclusion} == only_t1 and before.by_exclusion == set()
    # A candidate also seen in a followed journal stays.
    _put(conn, "Followed main topic", [("journal", "0021-9673")])
    again = removal_sets(conn, cfg.data_dir, {"retired"}, frozenset({"T1"}))
    assert ids["kept_topic_primary"] not in again.removed["retired"]


def test_status_counts_candidates_retired_by_topic_exclude(tmp_path):
    cfg, conn, ids = _retired_store(tmp_path)
    on = replace(cfg, discovery_cuts=("retired",), topic_exclude=("T1",))
    lines = status.cut_lines(conn, on)
    assert "  removed (no longer scored or triaged): retired 9; 9 in all" in lines
    assert "  retired because their topics are in topic_exclude (T1): 4" in lines


def test_a_topic_sighting_that_names_no_topic_is_followed_while_the_feed_is():
    # Such a sighting came from the topic list in use; it is never retired as an unfollowed topic.
    from zotwise.discovery.cuts import Followed
    followed = Followed(frozenset(), frozenset(), frozenset(), frozenset({"T1"}))
    assert followed.follows("topic", "") and not followed.follows("topic", "T2")


def test_cuts_with_no_store_says_so_on_stderr(tmp_path, monkeypatch, capsys):
    from zotwise.config import Config
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}', encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    assert command.discovery_main(["cuts"], None, FakeFactory()) == 1
    got = capsys.readouterr()
    assert "no candidates store yet" not in got.out, got.out
    assert "no candidates store yet" in got.err
