"""`discovery run --collect-only` with scoring, `discovery score [--report]`, `discovery status` and
`discovery topics`, end to end against a fake web and a fake embedder."""

import contextlib
import dataclasses
import io
import json
import urllib.request

import pytest

from zotwise.discovery import command
from zotwise.net import reset_hosts

from discovery_fakes import KEY, MAILTO, FakeWeb, crossref_item, crossref_page, openalex_page, openalex_work
from related_fakes import FAKE_MODEL, FAKE_REVISION, FakeFactory
from test_discovery_lists import AUTHORS, QUERIES, WATCHLIST

LIBRARY = [{"item_key": f"LIB0000{i}", "title": t, "abstract": a, "doi": f"10.5/lib{i}",
            "first_author": {"last": "Doe"}}
           for i, (t, a) in enumerate([("Protein A chromatography", "Antibody capture yields."),
                                       ("Depth filtration", "Harvest clarification capacity."),
                                       ("Ion exchange polishing", None),
                                       ("Viral clearance", "Nanofiltration of parvovirus."),
                                       ("Protein adsorption simulations", "Lysozyme on charged surfaces."),
                                       ("Resin selection", None)])]
BUDGET = {"X-RateLimit-Limit": "100000", "X-RateLimit-Remaining": "99000", "X-RateLimit-Reset": "3600"}


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _crossref(path, params):
    if params["filter"].startswith("issn:0021-9673"):
        return crossref_page([crossref_item("10.5/LIB0", title="Protein A chromatography", family="Doe"),
                              crossref_item("10.6/new", title="Protein A capture of antibodies",
                                            abstract="<jats:p>Antibody capture on resin.</jats:p>"),
                              crossref_item("10.6/bare", title="Cell culture media")], None)
    if params["filter"].startswith("issn:1936-122X"):
        return crossref_page([crossref_item("10.6/bio", title="Membrane biophysics", abstract="Lipids.")], None)
    return crossref_page([], None)


def _openalex(path, params):
    if params.get("group_by"):
        return {"group_by": [{"key": "https://openalex.org/T7", "count": 1000},
                             {"key": "https://openalex.org/T8", "count": 900000}]}
    flt = params.get("filter", "")
    if flt.startswith("doi:"):
        works = []
        for d in flt[4:].split("|"):
            if d.startswith("10.5/lib"):
                # Library lookups: five papers on T7 (specific), one on T8 is too few to count.
                w = openalex_work(f"W9{d[-1]}", d)
                topic = "T7" if d[-1] != "5" else "T8"
                w["primary_topic"] = {"id": f"https://openalex.org/{topic}", "display_name": f"Topic {topic}"}
                works.append(w)
            elif d == "10.6/bare":
                w = openalex_work("W50", d, inverted={"Media": [0], "for": [1], "cells": [2]})
                w["referenced_works"] = ["https://openalex.org/W90"]
                works.append(w)
        return openalex_page(works)
    if flt.startswith("topics.id:"):
        w = openalex_work("W60", "10.6/topic", title="Chromatography of proteins", topics=("T7",),
                          inverted={"Protein": [0], "chromatography": [1]})
        w["referenced_works"] = ["https://openalex.org/W91", "https://openalex.org/W92"]
        return openalex_page([w])
    return openalex_page([])


def _setup(tmp_path, monkeypatch, web):
    cfg = command.Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", crossref_mailto=MAILTO,
                         openalex_api_key=KEY, embedding_model=FAKE_MODEL, embedding_revision=FAKE_REVISION)
    folder = cfg.data_dir / "discovery"
    folder.mkdir(parents=True)
    for name, text in (("watchlist.toml", WATCHLIST), ("authors.toml", AUTHORS), ("queries.toml", QUERIES)):
        (folder / name).write_text(text, encoding="utf-8")
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY, "collections": []}),
                                                         encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(urllib.request, "urlopen", web)
    return cfg


def _main(argv):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out, FakeFactory())
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _rows(text):
    return {ln.split()[0]: ln.split()[1:] for ln in text.splitlines()
            if len(ln.split()) == 8 and ln.split()[1].isdigit()}


def test_dry_run_scores_and_shows_above_bar_then_report_and_status(tmp_path, monkeypatch, caplog):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,topic", "--since", "2026-11-14"])
    assert code == 0, text
    lines = text.splitlines()
    header = next(ln for ln in lines if ln.startswith("feed "))
    assert header.split()[-2:] == ["above", "bar"]
    rows = _rows(text)
    assert set(rows) == {"journal", "topic", "total"}
    assert rows["journal"][4:6] == ["3", "1"]      # with abstract, title only: after enrichment found one
    above = {name: int(r[-1]) for name, r in rows.items()}
    assert above["total"] == above["journal"] + above["topic"]
    assert any(ln.startswith("Model cold-") and "(computed now)" in ln for ln in lines)
    assert "Topic list: 1 topics (recomputed)" in lines
    # 10.6/bare was enriched (an abstract gained); the topic feed's candidate needed no lookup.
    assert any(ln.startswith("Enriched 1 of 3 (abstracts gained 1, unknown to OpenAlex 2") for ln in lines)
    assert any(ln.startswith("Scored 4; above the bar: title and abstract ") for ln in lines)

    # A second pass scores nothing new, and the report covers feeds, topics and journals.
    code, text = _main(["score", "--report"])
    assert code == 0, text
    lines = text.splitlines()
    assert any(ln.startswith("Model cold-") and "(stored)" in ln for ln in lines)
    assert "Enriched 0 of 0 (abstracts gained 0, unknown to OpenAlex 0, still due 0; 0 requests)" in lines
    assert any(ln.startswith("Scored 0;") for ln in lines)
    assert any(ln.startswith("Bars: title and abstract 0.") for ln in lines)
    pct = next(ln for ln in lines if ln.startswith("Library leave-one-out a, title and abstract (4): "))
    assert "p5 " in pct and "p25 " in pct and "p50 " in pct
    assert any(ln.startswith("Library leave-one-out a, title only (6): p5 ") for ln in lines)
    lowest = lines.index("The 10 library papers with the lowest a (title and abstract):")
    assert sum(1 for ln in lines[lowest + 1:lowest + 5] if " LIB0000" in ln) == 4
    by_feed = lines.index("By feed (candidates not in the library):")
    feed_rows = {ln.split()[0]: ln.split()[1:] for ln in lines[by_feed + 2:by_feed + 4]}
    assert feed_rows["journal"][:2] == ["3", "3"] and feed_rows["topic"][:2] == ["1", "1"]
    topics = lines.index("Topic feed, by topic:")
    assert lines[topics + 2].split()[:3] == ["T7", "Topic", "T7"]
    journals = lines.index("Journal feed, by journal:")
    assert lines[journals + 2].split()[:4] == ["Journal", "of", "Chromatography", "A"]
    assert lines[journals + 2].split()[4:6] == ["2", "2"]                 # most candidates first
    assert lines[journals + 3].split()[:3] == ["Annual", "Review", "of"]

    status = io.StringIO()
    assert command.discovery_main(["status"], status) == 0
    model = [ln for ln in status.getvalue().splitlines() if ln.startswith("Cold model cold-")]
    assert len(model) == 1 and "(in use): bar title and abstract 0." in model[0], model
    assert "  candidates scored 4, above the bar " in status.getvalue() and ", unscored 0" in status.getvalue()

    # The key never travels in a URL and never reaches the output or a run log.
    logs = "".join(p.read_text(encoding="utf-8") for p in (cfg.data_dir / "logs" / "runs").glob("*.log"))
    assert logs and all(KEY not in u for u, _ in web.requests)
    assert KEY not in text and KEY not in caplog.text and KEY not in logs and KEY not in status.getvalue()


def test_score_without_enrichment_sends_nothing(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex})
    _setup(tmp_path, monkeypatch, web)
    _main(["run", "--collect-only", "--feeds", "journal"])
    sent = len(web.requests)
    code, text = _main(["score", "--no-enrich"])
    assert code == 0 and len(web.requests) == sent
    assert "Enrichment skipped (--no-enrich)" in text


def test_score_without_a_model_says_so(tmp_path, monkeypatch):
    cfg = _setup(tmp_path, monkeypatch, FakeWeb({}))
    monkeypatch.setattr(command, "load_config", lambda: dataclasses.replace(cfg, embedding_model=None))
    code, text = _main(["score", "--no-enrich"])
    assert code == 1 and "embedding_model and embedding_revision must be set" in text


def test_topics_command_recomputes_and_lists(tmp_path, monkeypatch):
    web = FakeWeb({"api.openalex.org": _openalex})
    _setup(tmp_path, monkeypatch, web)
    code, text = _main(["topics"])
    assert code == 1 and "No topic list stored yet" in text and web.requests == []
    code, text = _main(["topics", "--recompute"])
    assert code == 0
    lines = text.splitlines()
    assert "discovery topics --recompute: 2 OpenAlex requests" in lines          # library lookup, yearly counts
    assert "Topic list of " in text and "1 kept of 1 topics held by 5 or more library papers" in text
    row = next(ln for ln in lines if ln.startswith("T7"))
    assert row.split()[:5] == ["T7", "5", "1000", "5.00", "kept"]
    assert all(KEY not in u for u, _ in web.requests) and KEY not in text
