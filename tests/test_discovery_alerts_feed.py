"""The scholar_alert feed in `discovery run`, the listing links, and weekly alert items
skipping the bar in triage's due query."""

import dataclasses
import json
from datetime import date, datetime, timedelta, timezone
from email.message import EmailMessage

import pytest

from zotwise.config import account_tag
from zotwise.discovery import command
from zotwise.discovery.alerts import imap as imap_mod
from zotwise.discovery.alerts.imap import MISSING, AlertAccessError
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.triage.inputs import due_rows, record
from zotwise.discovery.triage.store import ensure_tables

from discovery_fakes import FakeWeb, crossref_page, openalex_page, openalex_work
from test_discovery_alerts_imap import ALERTS, FakeImap
from test_discovery_run import _crossref, _main, _openalex, _setup, _no_waiting  # noqa: F401

NATURE = "https://www.nature.com/articles/s41586-021-1"


def _alert(n: int, when: date, listings) -> bytes:
    body = ""
    for title, url, line, snippet in listings:
        href = ("https://scholar.google.com/scholar_url?url=" + url.replace(":", "%3A").replace("/", "%2F")
                + "&amp;folt=kw")
        body += (f'<h3><a href="{href}" class="gse_alrt_title">{title}</a></h3>'
                 f'<div style="color:#006621">{line}</div><div class="gse_alrt_sni">{snippet}</div><br>')
    msg = EmailMessage()
    msg["Authentication-Results"] = "mx.google.com; dkim=pass header.i=@google.com header.d=google.com"
    msg["From"] = "Google Scholar Alerts <scholaralerts-noreply@google.com>"
    msg["To"] = ALERTS
    msg["Subject"] = "chromatography - new results"
    msg["Date"] = f"{when.strftime('%a, %d %b %Y')} 08:00:00 +0000"
    msg["Message-ID"] = f"<alert{n}@example.org>"
    msg.set_content(f"<html><body>{body}</body></html>", subtype="html")
    return bytes(msg)


def _web():
    def openalex(path, params):
        if params.get("filter", "").startswith("doi:") and "10.1038/s41586-021-1" in params["filter"]:
            return openalex_page([openalex_work("W9", "10.1038/s41586-021-1", title="Learning contact maps",
                                                author="Mia Nass")])
        return _openalex(path, params)

    def crossref(path, params):
        if "query.bibliographic" in params:
            return crossref_page([], None)
        if path.startswith("/works/"):
            return 404                     # the resolver's retraction check: no Crossref record here
        return _crossref(path, params)

    return FakeWeb({"api.crossref.org": crossref, "api.openalex.org": openalex})


def _with_alerts(tmp_path, monkeypatch, user=ALERTS, imap=None):
    cfg = dataclasses.replace(_setup(tmp_path, monkeypatch, _web()), scholar_imap_user=user)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(imap_mod, "keychain_password", lambda u, **k: "secret app password")
    if imap is not None:
        monkeypatch.setattr(imap_mod, "_default_connect", lambda *a: imap)
    return cfg


def test_the_feed_is_off_without_an_account(tmp_path, monkeypatch):
    _with_alerts(tmp_path, monkeypatch, user="")
    code, text = _main(["run", "--collect-only", "--feeds", "scholar_alert"])
    assert code == 0 and "scholar_alert: off, scholar_imap_user not set" in text
    assert "Scholar Alerts:" not in text


def test_an_access_failure_fails_the_feed_alone(tmp_path, monkeypatch):
    _with_alerts(tmp_path, monkeypatch)

    def missing(user, **kw):
        raise AlertAccessError(MISSING)
    monkeypatch.setattr(imap_mod, "keychain_password", missing)
    code, text = _main(["run", "--collect-only", "--feeds", "journal,scholar_alert"])
    assert code == 0 and f"scholar_alert failed: {MISSING}" in text      # journal finished: a partial run
    dois = {r[0] for r in open_store(store_path(tmp_path / "data")).execute("SELECT doi FROM candidates")}
    assert "10.6/new" in dois       # the journal feed ran and stored its works
    assert ALERTS not in text and "secret app password" not in text


def test_records_sightings_links_and_two_alerts_one_candidate(tmp_path, monkeypatch):
    today = datetime.now(timezone.utc).date()
    paper = ("Learning contact maps", NATURE, "M Nass1a, K Okafor - Nature, 2021", "Contact maps …")
    lone = ("An invented unmatched paper", "https://example.org/x", "Z Nobody - Some Journal, 2020", "Snippet text …")
    imap = FakeImap({1: _alert(1, today - timedelta(days=2), [paper, lone]),
                     2: _alert(2, today - timedelta(days=1), [paper])})
    cfg = _with_alerts(tmp_path, monkeypatch, imap=imap)
    code, text = _main(["run", "--collect-only", "--feeds", "scholar_alert"])
    assert code == 0, text
    assert ("Scholar Alerts: 2 messages (0 unparsed), 3 listings, matched doi_in_url 2, other identifiers 0, "
            "crossref 0, unmatched 1, ignored 0") in text
    assert any(line.startswith("scholar_alert") for line in text.splitlines())
    assert ALERTS not in text
    conn = open_store(store_path(cfg.data_dir))
    tag = account_tag(ALERTS)
    nature = conn.execute("SELECT * FROM candidates WHERE doi = '10.1038/s41586-021-1'").fetchone()
    assert nature["openalex_id"] == "W9"
    details = sorted(r[0] for r in conn.execute("SELECT detail FROM sightings WHERE cand_id = ? AND feed = 'scholar_alert'",
                                                (nature["cand_id"],)))
    assert details == [f"{tag}-7-1", f"{tag}-7-2"]
    other = conn.execute("SELECT * FROM candidates WHERE doi IS NULL").fetchone()
    assert other["title"] == "An invented unmatched paper" and other["abstract_source"] == "alert_snippet"
    assert other["title_only"] == 1 and other["abstract"] == "Snippet text …" and other["year"] == 2020
    assert json.loads(other["authors"]) == [{"family": "Nobody", "given": "Z"}]
    links = {(r["msg_uid"], r["idx"]): r["cand_id"] for r in conn.execute("SELECT * FROM alert_listings")}
    assert links == {(f"{tag}-7-1", 0): nature["cand_id"], (f"{tag}-7-1", 1): other["cand_id"],
                     (f"{tag}-7-2", 0): nature["cand_id"]}
    counts = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])
    assert counts["scholar_alerts"]["listings"] == 3


T0 = datetime(2026, 11, 25, 6, tzinfo=timezone.utc)


def _scored(conn, title, feed, run_id, above):
    cand_id = upsert(conn, Candidate(title, authors=({"family": "Roe"},)), feed, "d", run_id, T0)
    conn.execute("INSERT INTO scores (cand_id, model_version, score, above_bar) VALUES (?, 'm1', ?, ?)",
                 (cand_id, 0.9 if above else 0.1, int(above)))
    return cand_id


def test_weekly_alert_items_skip_the_bar_but_not_backlog_cuts_or_library(tmp_path):
    conn = open_store(store_path(tmp_path))
    ensure_tables(conn)
    conn.execute("UPDATE store_state SET value = '2026-12-12T00:00:00+00:00' WHERE key = 'dry_run_cutover'")
    for run_id, kind, start in (("r-week", "run", "2026-12-13T06:00:00+00:00"),
                                ("r-dry", "dry_run", "2026-12-01T06:00:00+00:00"),
                                ("r-dry-new", "dry_run", "2026-12-13T06:00:00+00:00"),
                                ("r-back", "backlog", "2026-12-13T06:00:00+00:00")):
        conn.execute("INSERT INTO runs (run_id, kind, start) VALUES (?, ?, ?)", (run_id, kind, start))
    conn.execute("INSERT INTO runs (run_id, kind, start, counts) VALUES ('r-collect', 'dry_run', "
                 "'2026-12-13T02:30:00+00:00', '{\"collect\": true}')")
    above = _scored(conn, "Above the bar", "journal", "r-week", True)
    weekly = _scored(conn, "Weekly alert below", "scholar_alert", "r-week", False)
    dry = _scored(conn, "Dry run alert below", "scholar_alert", "r-dry", False)
    backlog = _scored(conn, "Backlog alert below", "scholar_alert", "r-back", False)
    cut = _scored(conn, "Cut alert below", "scholar_alert", "r-week", False)
    owned = _scored(conn, "Library alert below", "scholar_alert", "r-week", False)
    plain = _scored(conn, "Plain below", "journal", "r-week", False)
    # A dry run after the cutover makes nothing due, an alert item or one above the bar.
    dry_new = _scored(conn, "New dry run alert below", "scholar_alert", "r-dry-new", False)
    dry_new_above = _scored(conn, "New dry run above", "journal", "r-dry-new", True)
    # A collect-only run's sighting makes a paper due as a real run's does, an alert item below the bar too.
    collected = _scored(conn, "Collected alert below", "scholar_alert", "r-collect", False)
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (owned,))
    conn.commit()
    due = {int(r["cand_id"]) for r in due_rows(conn, "m1", "p1", {cut})}
    assert due == {above, weekly, dry, collected}
    assert backlog not in due and plain not in due and dry_new not in due and dry_new_above not in due


def test_a_snippet_goes_to_triage_as_a_labelled_partial():
    row = {"cand_id": 1, "title": "T", "abstract": "Partial words …", "abstract_source": "alert_snippet",
           "title_only": 1, "venue": None, "year": 2021, "authors": "[]", "library_cites": None}
    rec = record(row, {"scholar_alert"}, [])
    assert rec["title_only"] is True
    assert rec["abstract"] == 'Title only. Scholar alert snippet (partial): "Partial words …"'
    plain = dict(row, abstract_source=None, abstract=None)
    assert record(plain, {"journal"}, [])["abstract"] is None


@pytest.mark.parametrize("feeds", ["scholar_alert", "journal,scholar_alert"])
def test_feeds_option_accepts_scholar_alert(feeds):
    from zotwise.discovery.run import choose_feeds
    assert "scholar_alert" in choose_feeds((), feeds)


class _OneWork:
    def get(self, url, params):
        return openalex_page([openalex_work("W5", "10.1/snip", inverted={"OpenAlex": [0], "abstract": [1]})])


def test_enrichment_replaces_a_snippet_with_the_openalex_abstract(tmp_path):
    from zotwise.discovery.enrich import enrich
    conn = open_store(store_path(tmp_path))
    cid = upsert(conn, Candidate("Snip", doi="10.1/snip", authors=({"family": "Roe"},), abstract="Partial …",
                                 abstract_source="alert_snippet"), "scholar_alert", "t-1-1", "r", T0)
    stats = enrich(_OneWork(), conn, "m1", set(), T0)
    row = conn.execute("SELECT * FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert stats.abstracts_gained == 1
    assert (row["abstract"], row["abstract_source"], row["title_only"]) == ("OpenAlex abstract", "openalex", 0)


def test_the_weekly_feed_leaves_the_backlog_alone(tmp_path, monkeypatch):
    """Old messages cached by `alerts fetch --since 2021-...` are neither matched nor sighted by the weekly feed."""
    today = datetime.now(timezone.utc).date()
    new = ("A new paper", "https://example.org/new", "A New - J, 2026", "New …")
    old = ("A 2021 paper", "https://example.org/old", "B Old - J, 2021", "Old …")
    imap = FakeImap({1: _alert(1, date(2021, 8, 12), [old]), 2: _alert(2, today - timedelta(days=1), [new])})
    cfg = _with_alerts(tmp_path, monkeypatch, imap=imap)
    # Cache both (as `alerts fetch --since 2021-08-01` would), then mark the old one matched (as `alerts match`).
    _main(["alerts", "fetch", "--since", "2021-08-01"])
    _main(["alerts", "parse"])
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("UPDATE alert_listings SET match = 'unmatched' WHERE raw_title = 'A 2021 paper'")
    conn.commit()
    code, text = _main(["run", "--collect-only", "--feeds", "scholar_alert"])
    assert code == 0 and "1 messages (0 unparsed), 1 listings" in text
    titles = {r[0] for r in conn.execute("SELECT title FROM candidates")}
    assert titles == {"A new paper"}


def test_matching_can_be_limited_to_an_account_and_a_date(tmp_path):
    from zotwise.discovery.alerts.matching import match_listings
    conn = open_store(store_path(tmp_path))
    for uid, acct, day in (("a-1-1", "a", "2026-11-20"), ("a-1-2", "a", "2021-08-12"), ("b-1-1", "b", "2026-11-20")):
        conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES (?, ?, ?, 'parsed')",
                     (uid, acct, day))
        conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) "
                     "VALUES (?, 0, ?, ?, 'A One - 2020')", (uid, day, f"Paper {uid}"))
    conn.commit()

    class _Empty:
        def get(self, url, params):
            return {"message": {"items": []}, "results": []}
    report = match_listings(conn, _Empty(), _Empty(), account="a", since=date(2026, 11, 1))
    assert report.unmatched == 1
    left = {r[0] for r in conn.execute("SELECT msg_uid FROM alert_listings WHERE match IS NULL")}
    assert left == {"a-1-2", "b-1-1"}


def test_a_title_only_sighting_is_linked_and_a_later_match_gives_its_candidate_the_doi(tmp_path, monkeypatch):
    """Matching stops before a listing; the run sights it title-only. The next run matches it: the late pass takes
    it again (its candidate has no DOI) and the candidate gets the DOI, with no second candidate."""
    from types import SimpleNamespace
    from zotwise.discovery.alerts.match import candidate_json
    from zotwise.discovery.feeds import scholar_alert as sa
    from zotwise.discovery.feeds.common import Clients, FeedResult, Window
    conn = open_store(store_path(tmp_path))
    tag = account_tag(ALERTS)
    conn.execute("INSERT INTO alert_messages (msg_uid, account, alert_date, status) VALUES ('m1', ?, '2026-11-20', "
                 "'parsed')", (tag,))
    conn.execute("INSERT INTO alert_listings (msg_uid, idx, alert_date, raw_title, raw_authors_venue) VALUES "
                 "('m1', 0, '2026-11-20', 'Membrane adsorbers for virus clearance', 'J Holloway - Biotechnol Prog, "
                 "2026')")
    conn.commit()
    matcher = {"match": None}

    def match(conn_, *a, **k):
        if matcher["match"]:
            rec = Candidate("Membrane adsorbers for virus clearance", doi="10.1002/btpr.9",
                            authors=({"family": "Holloway", "given": "J"},), year=2026)
            conn_.execute("UPDATE alert_listings SET match = 'crossref', doi = ?, record = ?, "
                          "match_note = 'title rank 1' WHERE msg_uid = 'm1'", (rec.doi, candidate_json(rec)))
            conn_.commit()
        return SimpleNamespace(requests=0, stopped=None if matcher["match"] else "budget")

    monkeypatch.setattr(sa, "fetch", lambda *a, **k: SimpleNamespace(warnings=[]))
    monkeypatch.setattr(sa, "parse_cached", lambda *a, **k: None)
    monkeypatch.setattr(sa, "match_listings", match)
    source = sa.AlertSource(tmp_path, ALERTS)

    def run(window, run_id):
        result, stats = FeedResult(sa.NAME), sa.AlertStats()
        sa.scholar_alert_feed(window, Clients(None, None, None), conn, source, T0, result, stats)
        for cand, detail in result.records:
            upsert(conn, cand, sa.NAME, detail, run_id, T0, weekly=True)
        sa.link_listings(conn, stats.sighted)
        return result

    assert len(run(Window(date(2026, 11, 15), date(2026, 11, 22)), "r1").records) == 1
    row = conn.execute("SELECT cand_id FROM alert_listings").fetchone()
    assert row["cand_id"] is not None                       # linked when sighted, title-only
    first = row["cand_id"]
    matcher["match"] = True
    assert len(run(Window(date(2026, 11, 23), date(2026, 11, 29)), "r2").records) == 1
    cands = conn.execute("SELECT cand_id, doi FROM candidates").fetchall()
    assert [tuple(c) for c in cands] == [(first, "10.1002/btpr.9")]
    # Once its candidate has the DOI, the late pass leaves it alone.
    assert run(Window(date(2026, 11, 30), date(2026, 12, 6)), "r3").records == []
