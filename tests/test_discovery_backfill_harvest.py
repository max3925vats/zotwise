"""`discovery backfill harvest`, against fake clients."""

import io
import json
import os
from datetime import date, datetime, timezone
from typing import Any, Dict, List, Mapping, Optional

import pytest

from zotwise.discovery import command, status
from zotwise.discovery.backfill import command as bc
from zotwise.discovery.backfill import harvest as bh
from zotwise.discovery.feeds import Clients
from zotwise.discovery.lists import Author, Journal, Lists, Query
from zotwise.discovery.run import last_ok_start
from zotwise.discovery.store import Candidate, backfill_only, not_weekly, open_store, store_path, upsert
from zotwise.net.http import Blocked, BudgetExhausted

from discovery_fakes import crossref_item, crossref_page, europepmc_page, europepmc_result, openalex_page, \
    openalex_work
from test_discovery_prefilter import _cfg

NOW = datetime(2026, 11, 26, 9, tzinfo=timezone.utc)
LISTS = Lists((Journal("J Chromatogr A", ("0021-9673",), "close"),), (Author("Lee", ("A1",), "Sam"),),
              (Query("q", "close", "chromatography"),))
ITEMS = [{"item_key": "LIB1", "title": "In the library", "doi": "10.5/lib", "first_author": {"last": "Doe"}}]


class Fake:
    """A JsonClient: records (url, params), answers from `answer(url, params)`."""

    def __init__(self, answer):
        self.answer = answer
        self.calls: List[Dict[str, str]] = []

    def get(self, url: str, params: Mapping[str, str]) -> Optional[Dict[str, Any]]:
        self.calls.append(dict(params))
        return self.answer(url, dict(params))


def _crossref(url, params):
    month = params["filter"].split("from-pub-date:")[-1][:7] if "from-pub-date" in params["filter"] else \
        params["filter"].split("from-posted-date:")[-1][:7]
    if "prefix" in params["filter"]:
        return crossref_page([], None)
    return crossref_page([crossref_item(f"10.1/{month}-j"), crossref_item("10.5/lib", title="In the library",
                                                                          family="Doe")], None)


def _openalex(url, params):
    month = params["filter"].split("from_publication_date:")[1][:7]
    return openalex_page([openalex_work(f"W{month}", f"10.2/{month}-a")])


def _europepmc(url, params):
    return europepmc_page([europepmc_result(None, title="No DOI here.")], "*", "*")


def _clients(crossref=_crossref, openalex=_openalex, europepmc=_europepmc) -> Clients:
    return Clients(Fake(crossref), Fake(openalex), Fake(europepmc))


def _store(tmp_path):
    return open_store(store_path(tmp_path))


FEEDS = ["journal", "author", "europepmc", "preprint"]


def test_months_oldest_first_bounded_one_run_per_unit(tmp_path):
    conn = _store(tmp_path)
    clients = _clients()
    report = bh.harvest(conn, clients, LISTS, ITEMS, ["2024-03", "2024-04"], FEEDS, NOW)
    assert [(u.month, u.feed) for u in report.units] == [(m, f) for m in ("2024-03", "2024-04") for f in FEEDS]
    assert all(u.status == "done" for u in report.units)
    j = [c["filter"] for c in clients.crossref.calls if "issn" in c["filter"]]
    assert j == ["issn:0021-9673,from-pub-date:2024-03-01,until-pub-date:2024-03-31",
                 "issn:0021-9673,from-pub-date:2024-04-01,until-pub-date:2024-04-30"]
    assert clients.openalex.calls[0]["filter"] == \
        "authorships.author.id:A1,from_publication_date:2024-03-01,to_publication_date:2024-03-31"
    assert "FIRST_PDATE:[2024-04-01 TO 2024-04-30]" in clients.europepmc.calls[1]["query"]
    runs = conn.execute("SELECT run_id, kind, outcome, counts FROM runs ORDER BY rowid").fetchall()
    assert len(runs) == 8 and all(r["kind"] == "backfill" and r["outcome"] == "ok" for r in runs)
    assert runs[0]["run_id"] == "backfill-2024-03-journal-20261126T090000Z"
    assert json.loads(runs[0]["counts"])["window"] == ["2024-03-01", "2024-03-31"]
    rows = conn.execute("SELECT month, feed, run_id, items, new, in_library, done_at FROM backfill_months").fetchall()
    assert len(rows) == 8 and all(r["done_at"] for r in rows)
    j = conn.execute("SELECT * FROM backfill_months WHERE month = '2024-03' AND feed = 'journal'").fetchone()
    assert (j["items"], j["new"], j["in_library"]) == (2, 2, 1)
    assert report.months_left == []
    # The paper in the library is marked so and is no candidate for triage; the others are backfill-only.
    lib = conn.execute("SELECT cand_id FROM candidates WHERE doi = '10.5/lib'").fetchone()[0]
    assert conn.execute("SELECT in_library FROM candidates WHERE cand_id = ?", (lib,)).fetchone()[0] == 1
    assert int(conn.execute("SELECT cand_id FROM candidates WHERE doi = '10.1/2024-03-j'").fetchone()[0]) \
        in backfill_only(conn)
    text = "\n".join(bh.report_lines(report))
    assert "2024-03" in text and "Months left in the range: none" in text


def test_done_units_skipped_and_an_errored_unit_retried(tmp_path):
    conn = _store(tmp_path)
    fail = {"on": True}

    def openalex(url, params):
        if fail["on"]:
            raise_network()
        return _openalex(url, params)

    bh.harvest(conn, _clients(openalex=openalex), LISTS, ITEMS, ["2024-03"], FEEDS, NOW)
    row = conn.execute("SELECT error, done_at FROM backfill_months WHERE feed = 'author'").fetchone()
    assert row["error"] and row["done_at"] is None
    fail["on"] = False
    clients = _clients(openalex=openalex)
    report = bh.harvest(conn, clients, LISTS, ITEMS, ["2024-03"], FEEDS, NOW.replace(hour=10))
    assert [(u.feed, u.status) for u in report.units] == [("journal", "skipped"), ("author", "done"),
                                                          ("europepmc", "skipped"), ("preprint", "skipped")]
    assert clients.crossref.calls == [] and len(clients.openalex.calls) == 1
    assert conn.execute("SELECT done_at FROM backfill_months WHERE feed = 'author'").fetchone()[0]


def raise_network():
    from zotwise.net.http import NetworkError
    raise NetworkError("HTTP 500 from openalex")


def test_redo_month_clears_the_chosen_feeds(tmp_path):
    conn = _store(tmp_path)
    bh.harvest(conn, _clients(), LISTS, ITEMS, ["2024-03"], FEEDS, NOW)
    assert bh.redo_month(conn, "2024-03", ["journal"]) == 1
    clients = _clients()
    report = bh.harvest(conn, clients, LISTS, ITEMS, ["2024-03"], FEEDS, NOW.replace(hour=11))
    assert [u.feed for u in report.units if u.status == "done"] == ["journal"]


def test_budget_and_block_stop_only_their_feeds(tmp_path):
    conn = _store(tmp_path)

    def budget(url, params):
        raise BudgetExhausted("OpenAlex daily budget below 10%", None)

    def blocked(url, params):
        raise Blocked("HTTP 403 from Crossref")

    clients = _clients(openalex=budget)
    report = bh.harvest(conn, clients, LISTS, ITEMS, ["2024-03", "2024-04"], FEEDS, NOW)
    status = {(u.month, u.feed): u.status for u in report.units}
    assert status[("2024-03", "author")] == "error" and status[("2024-04", "author")] == "stopped"
    assert status[("2024-04", "journal")] == "done" and status[("2024-04", "europepmc")] == "done"
    assert len(clients.openalex.calls) == 1
    assert any("OpenAlex daily budget" in s for s in report.stops)
    conn2 = open_store(store_path(tmp_path / "b"))
    clients = _clients(crossref=blocked)
    report = bh.harvest(conn2, clients, LISTS, ITEMS, ["2024-03", "2024-04"], FEEDS, NOW)
    status = {(u.month, u.feed): u.status for u in report.units}
    assert status[("2024-03", "journal")] == "error" and status[("2024-03", "preprint")] == "stopped"
    assert status[("2024-04", "journal")] == "stopped" and status[("2024-04", "author")] == "done"
    assert report.months_left == ["2024-03", "2024-04"]


def _weekly_run(conn, start: str):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("w1", "run", start, start, "ok", "{}"))
    conn.commit()


def test_cut_off_trims_and_refuses(tmp_path):
    conn = _store(tmp_path)
    today = date(2026, 11, 26)
    assert bh.last_allowed_month(conn, today) == "2026-10"         # no weekly run: before today's month
    _weekly_run(conn, "2026-11-29T06:00:00+00:00")                  # first window starts 2026-11-15
    assert bh.last_allowed_month(conn, today) == "2026-10"
    conn.execute("UPDATE runs SET start = '2026-11-10T06:00:00+00:00'")  # window starts 2026-10-27
    assert bh.last_allowed_month(conn, today) == "2026-09"
    months, note = bh.plan_months(conn, "2026-08", "2026-12", today)
    assert months == ["2026-08", "2026-09"] and "trimmed to 2026-09" in note
    with pytest.raises(bh.BackfillError):
        bh.plan_months(conn, "2026-10", "2026-12", today)
    with pytest.raises(bh.BackfillError):
        bh.plan_months(conn, "2025-05", "2025-01", today)
    assert bh.months_between("2023-11", "2024-02") == ["2023-11", "2023-12", "2024-01", "2024-02"]


def test_feeds_choice():
    assert bh.choose_feeds(None) == ["journal", "author", "topic", "europepmc", "preprint"]
    assert bh.choose_feeds("preprint,journal") == ["journal", "preprint"]
    with pytest.raises(bh.BackfillError, match="scholar_alert"):
        bh.choose_feeds("journal,scholar_alert")
    with pytest.raises(bh.BackfillError):
        bh.choose_feeds("nope")


def test_weekly_paper_stays_weekly_and_the_window_does_not_move(tmp_path):
    conn = _store(tmp_path)
    _weekly_run(conn, "2026-11-22T06:00:00+00:00")
    weekly = upsert(conn, Candidate("Old weekly", doi="10.1/2024-03-j"), "journal", "0021-9673", "w1", NOW)
    conn.commit()
    before = last_ok_start(conn)
    bh.harvest(conn, _clients(), LISTS, ITEMS, ["2024-03"], ["journal"], NOW)
    # The same (feed, detail) is one sighting, the first run's: the weekly one stays.
    sightings = [r[0] for r in conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (weekly,))]
    assert sightings == ["w1"]
    upsert(conn, Candidate("Old weekly", doi="10.1/2024-03-j"), "topic", "T9", sightings_run(conn), NOW)
    assert len(conn.execute("SELECT run_id FROM sightings WHERE cand_id = ?", (weekly,)).fetchall()) == 2
    assert weekly not in backfill_only(conn) and weekly not in not_weekly(conn)
    assert last_ok_start(conn) == before


def sightings_run(conn) -> str:
    return str(conn.execute("SELECT run_id FROM runs WHERE kind = 'backfill'").fetchone()[0])


def test_topic_feed_uses_the_stored_list(tmp_path, monkeypatch):
    from zotwise.discovery import run
    from zotwise.discovery.topics import TopicList
    conn = _store(tmp_path)
    monkeypatch.setattr(run, "ensure_topic_list", lambda *a: TopicList(["T1"], "2026-11-01"))
    clients = _clients()
    report = bh.harvest(conn, clients, LISTS, ITEMS, ["2024-03", "2024-04"], ["topic"], NOW)
    assert clients.openalex.calls[0]["filter"] == \
        "topics.id:T1,from_publication_date:2024-03-01,to_publication_date:2024-03-31"
    assert report.notes == ["Topic list: 1 topics (of 2026-11-01)"]


def test_command_refuses_without_months_and_holds_the_lock(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(bc, "load_lists", lambda path: LISTS)
    out = io.StringIO()
    assert command.discovery_main(["backfill", "harvest", "--to", "2024-03"], out) == 2
    assert "--from YYYY-MM is required" in capsys.readouterr().err
    out = io.StringIO()
    assert command.discovery_main(["backfill", "harvest", "--from", "2024-03", "--to", "2024-03", "--feeds",
                                   "scholar_alert"], out) == 2
    assert "scholar_alert has no backfill" in capsys.readouterr().err
    (cfg.data_dir / "discovery.lock").write_text(f"pid {os.getpid()} zotwise ingest\n", encoding="utf-8")
    out = io.StringIO()
    assert command.discovery_main(["backfill", "harvest", "--from", "2024-03", "--to", "2024-03"], out) == 5
    assert "holds" in capsys.readouterr().err
    assert not conn_has_backfill(cfg)


def conn_has_backfill(cfg) -> bool:
    path = store_path(cfg.data_dir)
    if not path.exists():
        return False
    conn = open_store(path)
    return conn.execute("SELECT COUNT(*) FROM backfill_months").fetchone()[0] > 0


def test_status_reads_months_and_candidates(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    bh.harvest(conn, _clients(), LISTS, ITEMS, ["2024-03"], FEEDS, NOW)
    conn.close()
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["backfill", "status"], out) == 0
    text = out.getvalue()
    assert "journal: months done 1 (2024-03 to 2024-03), failed 0" in text
    assert "candidates backfill-only 3, scored 0, triaged 0" in text


def test_status_counts_a_month_cleared_for_a_redo_apart_from_a_failed_one(tmp_path, monkeypatch):
    # A month `--redo-month` cleared, or one not fetched yet, has no done time and no error: it is not a failure.
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    conn.executemany("INSERT INTO backfill_months (month, feed, error, done_at) VALUES (?, 'journal', ?, ?)",
                     [("2024-01", None, "t"), ("2024-02", "crossref 503", None), ("2024-03", None, None)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["backfill", "status"], out) == 0
    assert "journal: months done 1 (2024-01 to 2024-03), failed 1, to fetch again 1" in out.getvalue()


def test_discovery_status_gains_a_backfill_line(tmp_path):
    conn = _store(tmp_path)
    bh.harvest(conn, _clients(), LISTS, ITEMS, ["2024-03"], FEEDS, NOW)
    assert status.backfill_status_line(conn) == ("Backfill candidates (not in the weekly run, outside the library, "
                                                 "not cut): 3, scored under the bar in use 0, triaged 0")
    assert status.backfill_status_line(None) == "Backfill candidates: none"
