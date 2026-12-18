"""`discovery run --collect-only`, `--plan`, `library-abstracts` and the window rule, against a fake web."""

import contextlib
import dataclasses
import io
import json
import sqlite3
import urllib.request
from datetime import date, datetime, timedelta, timezone

import pytest

from zotwise.config import Config
from zotwise.discovery import command
from zotwise.discovery.run import window_for
from zotwise.discovery.store import open_store, store_path
from zotwise.net import reset_hosts

from discovery_fakes import (KEY, MAILTO, FakeWeb, crossref_item, crossref_page, openalex_page, openalex_work)
from test_discovery_lists import AUTHORS, QUERIES, WATCHLIST

LIBRARY = [{"item_key": f"K{i:07d}", "title": f"Library paper {i}", "abstract": "Has one." if i % 2 else None,
            "doi": f"10.5/lib{i}", "first_author": {"last": "Doe"}} for i in range(6)]
LIBRARY.append({"item_key": "KNODOI00", "title": "Old paper", "abstract": None, "doi": None,
                "first_author": {"last": "Roe"}})
BUDGET = {"X-RateLimit-Limit": "100000", "X-RateLimit-Remaining": "99000", "X-RateLimit-Reset": "3600"}


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def _setup(tmp_path, monkeypatch, web: FakeWeb, items=LIBRARY) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", crossref_mailto=MAILTO,
                 openalex_api_key=KEY)
    folder = cfg.data_dir / "discovery"
    folder.mkdir(parents=True)
    for name, text in (("watchlist.toml", WATCHLIST), ("authors.toml", AUTHORS), ("queries.toml", QUERIES)):
        (folder / name).write_text(text, encoding="utf-8")
    cfg.zotero_out_dir.mkdir(parents=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(urllib.request, "urlopen", web)
    return cfg


def _main(argv) -> tuple:
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _openalex(path, params):
    flt = params.get("filter", "")
    if params.get("group_by") == "primary_topic.id":
        # Yearly works per topic: T7 is specific (6 library papers per 1,000 works).
        return {"group_by": [{"key": "https://openalex.org/T7", "key_display_name": "Chromatography", "count": 1000}]}
    if flt.startswith("doi:"):
        # Library lookups: every library DOI has primary topic T7 and an abstract.
        works = [openalex_work(f"W{d[-1]}", d, inverted={"OpenAlex": [0], "abstract": [1]}) for d in flt[4:].split("|")]
        for w in works:
            w["primary_topic"] = {"id": "https://openalex.org/T7", "display_name": "Chromatography"}
        return openalex_page(works)
    if flt.startswith("topics.id:T7"):
        return openalex_page([openalex_work("W100", "10.6/topic", topics=("T7",))])
    return openalex_page([])


def _crossref(path, params):
    if params["filter"].startswith("issn:0021-9673"):
        return crossref_page([crossref_item("10.5/LIB1", title="Library paper 1", family="Doe"),
                              crossref_item("10.6/new", abstract="<jats:p>New.</jats:p>"),
                              crossref_item("10.6/notitle-abstract")], None)
    return crossref_page([], None)


def test_dry_run_with_one_feed_failing(tmp_path, monkeypatch, caplog):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex,
                   "www.ebi.ac.uk": lambda path, params: 400}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,topic,europepmc", "--since", "2026-11-14"])
    assert code == 0        # some feeds finished: a partial run, not a failed one
    lines = text.splitlines()
    assert lines[0].startswith("discovery run (collect only): window 2026-11-14 to ")
    assert lines[0].endswith("feeds journal, topic, europepmc")
    assert lines[1] == "Lists: 2 journals, 2 authors, 1 queries (1 journal off, 1 author unconfirmed)"
    assert "Topic list: 1 topics (recomputed)" in lines
    rows = {ln.split()[0]: ln.split()[1:] for ln in lines if len(ln.split()) == 8 and ln.split()[1].isdigit()}
    # requests, items, new, in library, with abstract, title only, above bar ("-": no embedding model here)
    assert rows["journal"] == ["2", "3", "3", "1", "1", "2", "-"]          # one request per enabled journal
    assert rows["topic"] == ["3", "1", "1", "0", "0", "1", "-"]   # library lookup, yearly counts, one topic request
    assert rows["europepmc"] == ["1", "0", "0", "0", "0", "0", "-"]
    assert rows["total"] == ["6", "4", "4", "1", "1", "3", "-"]
    assert "Scoring skipped: embedding_model and embedding_revision must be set in config.toml" in lines
    assert any(ln.startswith("europepmc failed: HTTP 400 from https://www.ebi.ac.uk/") for ln in lines)
    assert "OpenAlex budget left today: 99,000 of 100,000" in lines
    # stdout ends with the log path; the feed's error is on stderr, after it here.
    assert lines[-2].startswith("Log: ") and lines[-1].startswith("europepmc failed: ")
    conn = open_store(store_path(cfg.data_dir))
    run = conn.execute("SELECT kind, outcome, counts FROM runs").fetchone()
    assert (run["kind"], run["outcome"]) == ("dry_run", "partial: europepmc")
    assert json.loads(run["counts"])["feeds"]["journal"]["in_library"] == 1
    assert conn.execute("SELECT in_library FROM candidates WHERE doi = '10.5/lib1'").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM library_abstracts").fetchone()[0] == 6
    assert conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0] == 0
    conn.close()
    # The key never travels in a URL and never reaches the output or the run log.
    log = (cfg.data_dir / "logs" / "runs").glob("*.log")
    every_log = "".join(p.read_text(encoding="utf-8") for p in log)
    assert all(KEY not in url for url, _ in web.requests)
    assert KEY not in text and KEY not in caplog.text and KEY not in every_log
    assert every_log    # a run log was written


def test_a_crossref_block_fails_journal_and_preprint_only(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": lambda path, params: 403, "api.openalex.org": _openalex,
                   "www.ebi.ac.uk": lambda path, params: {"resultList": {"result": []}, "nextCursorMark": "*"}})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,author,preprint"])
    assert code == 0        # author finished, so the run is partial
    failed = [ln.split()[0] for ln in text.splitlines() if ln.split()[1:2] == ["failed:"]]
    assert failed == ["journal", "preprint"]
    conn = sqlite3.connect(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "partial: journal, preprint"
    conn.close()


def test_plan_lists_requests_and_sends_and_writes_nothing(tmp_path, monkeypatch, verbose):
    web = FakeWeb({})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["run", "--plan", "--feeds", "journal", "--since", "2026-11-14"])
    assert code == 0 and web.requests == []
    gets = [ln.strip() for ln in text.splitlines() if ln.strip().startswith("GET ")]
    assert gets[0] == ("GET https://api.crossref.org/works?filter=issn:0021-9673,issn:1873-3778,"
                       "from-created-date:2026-11-14&"
                       "select=DOI,title,abstract,container-title,ISSN,issued,posted,author,type,updated-by&rows=1000&cursor=*")
    assert len(gets) == 2   # one per enabled journal: JCA (both ISSNs), Annual Review of Biophysics; J Phys Chem A is off
    assert not store_path(cfg.data_dir).exists() and not (cfg.data_dir / "logs").exists()
    assert MAILTO not in text and KEY not in text


def test_plan_for_topics_lists_the_library_lookups_first(tmp_path, monkeypatch, verbose):
    _setup(tmp_path, monkeypatch, FakeWeb({}))
    code, text = _main(["run", "--plan", "--feeds", "topic"])
    assert code == 0
    assert "the topic list is due: 6 library DOIs to look up first, in 1 requests like" in text


def test_run_without_dry_run_waits_two_hours_for_a_held_lock_then_stops(tmp_path, monkeypatch):
    """A held lock makes the run wait up to 2 hours, checking every 10 minutes, then stop with one
    line; it never takes the lock, and sends nothing."""
    import os
    import time

    from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
    web = FakeWeb({})
    cfg = _setup(tmp_path, monkeypatch, web)
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest\n")
    slept = []
    monkeypatch.setattr(time, "sleep", slept.append)
    code, text = _main(["run"])
    assert code == 5 and "holds" in text and "still held after 120 minutes" in text
    assert slept == [600] * 12 and web.requests == []
    assert (cfg.data_dir / LOCK_NAME).read_text().startswith(f"pid {os.getpid()} ingest")


def test_unknown_feed_is_an_error(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, FakeWeb({}))
    code, text = _main(["run", "--plan", "--feeds", "journal,snowball"])
    assert code == 1 and "'snowball' is not a built feed" in text


# library-abstracts

def test_library_abstracts_stores_found_and_none_then_nothing_is_due(tmp_path, monkeypatch):
    def openalex(path, params):
        dois = params["filter"][4:].split("|")
        return openalex_page([openalex_work("W1", dois[0], inverted={"Found": [0], "it": [1]})])

    web = FakeWeb({"api.openalex.org": openalex})
    cfg = _setup(tmp_path, monkeypatch, web)
    code, text = _main(["library-abstracts"])
    assert code == 0
    assert "3 library papers with a DOI and no Zotero abstract to look up, and 3 more for their OpenAlex ID" in text
    assert "requests 1, abstracts found 1, none in OpenAlex 5, failed (still due) 0" in text
    assert "library OpenAlex IDs stored: 1" in text
    conn = sqlite3.connect(store_path(cfg.data_dir))
    stored = dict(conn.execute("SELECT doi, abstract FROM library_abstracts"))
    ids = dict(conn.execute("SELECT doi, openalex_id FROM library_topics"))
    conn.close()
    assert stored == {"10.5/lib0": "Found it", **{f"10.5/lib{i}": None for i in range(1, 6)}}
    assert ids == {"10.5/lib0": "W1", **{f"10.5/lib{i}": None for i in range(1, 6)}}
    code, text = _main(["library-abstracts"])
    assert "0 library papers" in text and "and 0 more" in text and len(web.requests) == 1
    # Status counts the stored abstract against the item it belongs to.
    out = io.StringIO()
    assert command.discovery_main(["status"], out) == 0
    assert "  with an abstract: 4 (Zotero 3, OpenAlex 1)" in out.getvalue()


def test_library_abstracts_stops_when_the_budget_runs_low(tmp_path, monkeypatch):
    items = [{"item_key": f"B{i:07d}", "title": f"P {i}", "abstract": None, "doi": f"10.7/{i}"} for i in range(120)]
    low = {"X-RateLimit-Limit": "1000", "X-RateLimit-Remaining": "50", "X-RateLimit-Reset": "midnight"}
    web = FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])}, headers={"api.openalex.org": low})
    cfg = _setup(tmp_path, monkeypatch, web, items)
    code, text = _main(["library-abstracts"])
    assert code == 1 and len(web.requests) == 1
    assert "failed (still due) 70" in text and "Stopped: OpenAlex daily budget below 10%" in text
    assert "run again after the reset" in text
    conn = sqlite3.connect(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM library_abstracts").fetchone()[0] == 50
    conn.close()


# The window rule and the topic list's redo rule

def test_window_rule(tmp_path):
    conn = open_store(store_path(tmp_path))
    today = date(2026, 11, 22)
    assert window_for(conn, today, 7).start == date(2026, 11, 8)              # first run: 14 days
    assert window_for(conn, today, 7, date(2026, 11, 14)).start == date(2026, 11, 14)
    rows = [("a", "run", "2026-11-15T06:00:00+00:00", "ok"), ("b", "run", "2026-11-20T06:00:00+00:00", "failed: topic"),
            ("c", "dry_run", "2026-11-21T06:00:00+00:00", "ok")]
    conn.executemany("INSERT INTO runs (run_id, kind, start, outcome) VALUES (?,?,?,?)", rows)
    # The last ok real run, less the overlap; failed runs and dry runs do not move it.
    assert window_for(conn, today, 7).start == date(2026, 11, 8)
    assert window_for(conn, today, 3).start == date(2026, 11, 12)
    assert window_for(None, today, 7).end == today
    conn.close()


def test_a_real_run_whose_triage_stops_still_moves_the_window(tmp_path, monkeypatch):
    # The window moves once the feeds finish without error, whatever happens to triage and the note: a run whose
    # triage stops at a cap is the start of the next window.
    import argparse
    from zotwise.discovery.sunday_usage import SundayTriage
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    cfg = _setup(tmp_path, monkeypatch, web)
    monkeypatch.setattr(command, "sunday_triage",
                        lambda *a, **k: SundayTriage(3, "usage cap: 5-hour 91% over 90%", hand_stop=True))
    args = argparse.Namespace(plan=False, collect_only=False, feeds="journal", since=None, scheduled=False,
                              run_id="20261215T060000Z-discovery-run")
    items = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
    with contextlib.redirect_stderr(io.StringIO()):
        code = command._run(cfg, items, args, io.StringIO())
    assert code == 3
    conn = open_store(store_path(cfg.data_dir))
    row = conn.execute("SELECT outcome, counts FROM runs WHERE run_id = ?", (args.run_id,)).fetchone()
    assert row[0] == "ok" and json.loads(row[1])["triage"]["code"] == 3
    started = datetime.fromisoformat(conn.execute("SELECT start FROM runs WHERE run_id = ?",
                                                  (args.run_id,)).fetchone()[0])
    later = started.date() + timedelta(days=7)
    assert window_for(conn, later, 2).start == started.date() - timedelta(days=2)
    conn.close()


def test_status_counts_candidates_by_feed_and_in_library(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref})
    cfg = _setup(tmp_path, monkeypatch, web)
    _main(["run", "--collect-only", "--feeds", "journal"])
    cfg2 = dataclasses.replace(cfg)
    monkeypatch.setattr(command, "load_config", lambda: cfg2)
    out = io.StringIO()
    command.discovery_main(["status"], out)
    assert "  in the library: 1, not in the library: 2" in out.getvalue()
    assert "  sightings by feed (all runs; a paper counts once in each feed that saw it): journal 3" in out.getvalue()


def test_first_window_reaches_back_fourteen_days():
    assert timedelta(days=14) == date(2026, 11, 22) - window_for(None, date(2026, 11, 22), 7).start


def test_dry_run_logs_and_stores_a_bulk_import_day(tmp_path, monkeypatch):
    web = FakeWeb({"api.crossref.org": _crossref, "api.openalex.org": _openalex}, headers={"api.openalex.org": BUDGET})
    today = datetime.now(timezone.utc).date().isoformat()
    bulk = [{"item_key": f"B{i:07d}", "title": f"Bulk {i}", "date_added": f"{today}T09:00:00Z",
             "collections": []} for i in range(51)]
    cfg = _setup(tmp_path, monkeypatch, web, items=LIBRARY + bulk)
    code, text = _main(["run", "--collect-only", "--feeds", "journal", "--since", "2026-11-14"])
    line = (f"51 papers were added on {today} outside your Reference collections. If they're for learning only, "
            "move them to Reference.")
    assert code == 0 and line in text.splitlines()
    conn = open_store(store_path(cfg.data_dir))
    assert json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["bulk_imports"] == [line]
    conn.close()


def test_run_help_says_a_real_run_first_adds_ticked_papers_to_zotero(capsys):
    # A real run writes to Zotero before any feed: the ticked papers go into discovery_add_collection.
    import pytest
    from zotwise import cli
    with pytest.raises(SystemExit):
        cli.main(["discovery", "run", "--help"])
    text = " ".join(capsys.readouterr().out.split())
    assert "first adds the ticked papers to Zotero (into discovery_add_collection)" in text
    assert text.index("adds the ticked papers") < text.index("fetches the feeds")
