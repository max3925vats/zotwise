"""Published versions for every feed's preprints (preprints.py, preprints_command.py) on recorded responses: each
source through the shared lookup, a preprint merged into a stored published version with its verdicts, labels and
`shown` rows, a published candidate created with `preprint_doi`, a library preprint flagged and listed, the
monthly recheck's limits and budget stop, and the catch-up resuming after a stop. No network."""

import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from zotwise.discovery import command
from zotwise.discovery import prefilter as pf
from zotwise.discovery import preprints as pp
from zotwise.discovery import preprints_command as pc
from zotwise.discovery.alerts.match import TitleRule
from zotwise.discovery.alerts.registry import Registry
from zotwise.discovery.library_preprints import due as library_due
from zotwise.discovery.published import CANDIDATE_ORDER, PreprintFinder
from zotwise.discovery.store import Candidate, open_store, store_path, upsert

from alert_fakes import FakeCrossref, FakeJson, FakeOpenAlex, arxiv_feed, cr_item, oa_work
from discovery_fakes import FakeWeb
from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, _cfg, _oa

NOW = datetime(2026, 12, 8, 6, tzinfo=timezone.utc)
TITLE = "Learning contact maps for antibody chromatography"
PUBLISHED = "10.1021/acs.jcim.2c00001"
V = "cold-v1"                 # the score in use in these tests


def _finder(oa=None, cr=None, arxiv=None, biorxiv=None):
    reg = Registry(oa or FakeOpenAlex(), cr or FakeCrossref(), None, None)
    return PreprintFinder(reg, TitleRule(), arxiv, biorxiv)


def _store(tmp_path):
    return open_store(store_path(tmp_path))


def _preprint(conn, doi, title=TITLE, run_id="run-1", feed="preprint", work_type="posted-content", year=2026,
              pub_date=None, above=True):
    """A preprint sighted by `run_id`, scored under V: above the bar by default (only those are looked up)."""
    cid = upsert(conn, Candidate(title, doi=doi, authors=({"family": "Holloway"},), year=year, pub_date=pub_date,
                                 work_type=work_type, is_preprint=True), feed, "10.1101", run_id, NOW)
    _score(conn, cid, above)
    return cid


def _score(conn, cid, above):
    conn.execute("INSERT OR REPLACE INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, ?, '{}', 0.5, ?, ?)", (cid, V, int(above), NOW.isoformat()))
    conn.commit()


def _run(conn, finder, rows, items=()):
    return pp.look_up(conn, finder, rows, list(items), lambda: NOW)


def _published_oa(extra=None):
    return FakeOpenAlex({PUBLISHED: oa_work(PUBLISHED, title=TITLE), **(extra or {})})


# Each source through the shared lookup

def test_arxiv(tmp_path):
    conn = _store(tmp_path)
    pre = "10.48550/arxiv.2109.01278"
    _preprint(conn, pre, work_type="preprint")
    arxiv = FakeJson({"https://export.arxiv.org/api/query": arxiv_feed({"2109.01278": PUBLISHED})})
    stats = _run(conn, _finder(_published_oa(), arxiv=arxiv), pp.new_due(conn, "run-1", version=V))
    assert stats.found == {"arxiv": 1} and stats.created == 1
    row = conn.execute("SELECT doi, preprint_doi, published_source FROM candidates").fetchone()
    assert tuple(row) == (PUBLISHED, pre, "arxiv")


def test_biorxiv(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    _preprint(conn, pre)
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [
        {"version": "1", "published": PUBLISHED}]}})
    stats = _run(conn, _finder(_published_oa(), biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V))
    assert stats.found == {"biorxiv": 1}


def test_crossref_relation(tmp_path):
    conn = _store(tmp_path)
    pre = "10.26434/chemrxiv-2021-abc12-v2"
    _preprint(conn, pre)
    cr = FakeCrossref({pre: cr_item(pre, title=TITLE, work_type="posted-content",
                                    relation={"is-preprint-of": [{"id-type": "doi", "id": PUBLISHED}]})})
    assert _run(conn, _finder(_published_oa(), cr), pp.new_due(conn, "run-1", version=V)).found == {"crossref relation": 1}


def test_openalex_location_comes_before_the_per_preprint_steps(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    _preprint(conn, pre)
    loc = [{"source": {"type": "journal"}, "landing_page_url": f"https://doi.org/{PUBLISHED}"}]
    oa = _published_oa({pre: oa_work(pre, title=TITLE, work_type="preprint", locations=loc)})
    biorxiv = FakeJson({})
    stats = _run(conn, _finder(oa, biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V))
    assert stats.found == {"openalex location": 1} and biorxiv.calls == []     # no bioRxiv request needed
    assert CANDIDATE_ORDER[:2] == ("arxiv", "openalex location")


def test_title_search(tmp_path):
    conn = _store(tmp_path)
    pre = "10.20944/preprints202311.0729.v1"
    _preprint(conn, pre, year=2023)
    cr = FakeCrossref({pre: cr_item(pre, title=TITLE, work_type="posted-content", year=2023)},
                      search=lambda q, p: [cr_item(PUBLISHED, title=TITLE, year=2024)])
    assert _run(conn, _finder(_published_oa(), cr), pp.new_due(conn, "run-1", version=V)).found == {"title search": 1}


def test_nothing_found_marks_the_preprint_looked_up(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    cid = _preprint(conn, pre)
    stats = _run(conn, _finder(), pp.new_due(conn, "run-1", version=V))
    assert stats.checked == 1 and not stats.found
    row = conn.execute("SELECT published_checked_at, published_source FROM candidates WHERE cand_id = ?", (cid,)).fetchone()
    assert row[0] == NOW.isoformat() and row[1] is None
    assert pp.new_due(conn, "run-1", version=V) == []


# Stored and merged, never swapped in place

def test_a_preprint_merges_into_a_stored_published_version_keeping_its_judgements(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    src = _preprint(conn, pre)
    dst = upsert(conn, Candidate(TITLE, doi=PUBLISHED, work_type="journal-article"), "journal", "0021-9673", "run-0",
                 NOW)
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict) VALUES (?, 'h', 'close')", (src,))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source) VALUES (?, 'pos', 1, 'tick')", (src,))
    conn.execute("INSERT INTO shown (cand_id, note_date, section) VALUES (?, '2026-11-29', 'close')", (src,))
    conn.commit()
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [{"published": PUBLISHED}]}})
    stats = _run(conn, _finder(_published_oa(), biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V))
    assert stats.merged == 1 and stats.created == 0
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE cand_id = ?", (src,)).fetchone()[0] == 0
    assert conn.execute("SELECT verdict FROM triage WHERE cand_id = ?", (dst,)).fetchone()[0] == "close"
    assert conn.execute("SELECT label FROM labels WHERE cand_id = ?", (dst,)).fetchone()[0] == "pos"
    assert conn.execute("SELECT section FROM shown WHERE cand_id = ?", (dst,)).fetchone()[0] == "close"
    feeds = {r[0] for r in conn.execute("SELECT feed FROM sightings WHERE cand_id = ?", (dst,))}
    assert feeds == {"journal", "preprint"}
    row = conn.execute("SELECT preprint_doi, published_source FROM candidates WHERE cand_id = ?", (dst,)).fetchone()
    assert tuple(row) == (pre, "biorxiv")


def test_a_merge_held_back_by_a_batch_still_out_counts_as_deferred_not_merged(tmp_path):
    from zotwise.discovery.triage.store import ensure_tables
    conn = _store(tmp_path)
    ensure_tables(conn)
    pre = "10.1101/2021.07.13.452154"
    src = _preprint(conn, pre)
    upsert(conn, Candidate(TITLE, doi=PUBLISHED, work_type="journal-article"), "journal", "0021-9673", "run-0", NOW)
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{src}]",))
    conn.commit()
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [{"published": PUBLISHED}]}})
    stats = _run(conn, _finder(_published_oa(), biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V))
    assert conn.execute("SELECT COUNT(*) FROM candidates WHERE cand_id = ?", (src,)).fetchone()[0] == 1
    assert stats.merged == 0 and stats.waiting == 1
    line = stats.lines("Published versions")[0]
    assert "merged into a stored candidate 0" in line and "1 merge deferred" in line


def test_a_published_verdict_is_kept_over_the_preprints(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    src = _preprint(conn, pre)
    dst = upsert(conn, Candidate(TITLE, doi=PUBLISHED), "journal", "x", "run-0", NOW)
    conn.executemany("INSERT INTO triage (cand_id, prompt_hash, verdict) VALUES (?, 'h', ?)",
                     [(src, "close"), (dst, "not")])
    conn.commit()
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [{"published": PUBLISHED}]}})
    _run(conn, _finder(_published_oa(), biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V))
    assert [r[0] for r in conn.execute("SELECT verdict FROM triage")] == ["not"]


def test_a_new_published_candidate_takes_the_preprint_and_a_library_preprint_is_flagged(tmp_path):
    conn = _store(tmp_path)
    pre = "10.1101/2021.07.13.452154"
    cid = _preprint(conn, pre, title="A preprint title that changed before publication")
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (cid,))
    conn.commit()
    items = [{"doi": pre, "title": "A preprint title that changed before publication",
              "first_author": {"last": "Holloway"}}]
    biorxiv = FakeJson({f"https://api.biorxiv.org/details/biorxiv/{pre}": {"collection": [{"published": PUBLISHED}]}})
    stats = _run(conn, _finder(_published_oa(), biorxiv=biorxiv), pp.new_due(conn, "run-1", version=V), items)
    assert stats.created == 1 and stats.library_flagged == 1
    row = conn.execute("SELECT doi, preprint_doi, in_library, library_has_preprint FROM candidates").fetchone()
    assert tuple(row) == (PUBLISHED, pre, 1, 1)
    assert [r["doi"] for r in library_due(conn, weekly=True)] == [PUBLISHED]


def test_a_cut_preprint_is_not_looked_up(tmp_path):
    conn = _store(tmp_path)
    cid = _preprint(conn, "10.1101/2021.07.13.452154")
    assert pp.new_due(conn, "run-1", skip={cid}, version=V) == []
    assert pp.new_due(conn, "another-run", version=V) == []


# The monthly recheck

def test_recheck_honours_days_cap_and_age(tmp_path):
    conn = _store(tmp_path)
    ids = {}
    for name, checked_days, pub_date in (("fresh", 10, "2026-06-01"), ("old1", 40, "2026-01-01"),
                                         ("old2", 50, "2025-01-01"), ("old3", 60, "2025-06-01"),
                                         ("too_old", 90, "2022-01-01")):
        ids[name] = _preprint(conn, f"10.1101/{name}", title=f"Preprint {name}", pub_date=pub_date)
        conn.execute("UPDATE candidates SET published_checked_at = ? WHERE cand_id = ?",
                     ((NOW - timedelta(days=checked_days)).isoformat(), ids[name]))
    conn.commit()
    rows = pp.recheck_due(conn, NOW, days=30, years=3, cap=2, version=V)
    assert [r["cand_id"] for r in rows] == [ids["old3"], ids["old2"]]          # oldest first, capped
    assert {r["cand_id"] for r in pp.recheck_due(conn, NOW, 30, 3, 10, version=V)} == {ids["old1"], ids["old2"],
                                                                                          ids["old3"]}
    assert pp.recheck_due(conn, NOW, 30, 3, 0, version=V) == []


def test_a_budget_stop_ends_the_pass_with_a_line(tmp_path):
    conn = _store(tmp_path)
    _preprint(conn, "10.1101/a", title="Preprint a")
    stats = _run(conn, _finder(FakeOpenAlex(budget=True)), pp.new_due(conn, "run-1", version=V))
    assert stats.stopped and stats.checked == 0
    assert any(ln.startswith("  stopped early:") for ln in stats.lines("Preprints"))
    assert len(pp.new_due(conn, "run-1", version=V)) == 1          # still never looked up


# The catch-up

class _BudgetAfter(FakeOpenAlex):
    """Answers `n` requests, then stops on the daily budget."""

    def __init__(self, n, **kw):
        super().__init__(**kw)
        self.n = n

    def get(self, url, params):
        self.budget = len(self.calls) >= self.n
        return super().get(url, params)


def test_the_catch_up_resumes_after_a_stop(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    for i in range(5):
        _preprint(conn, f"10.1101/p{i}", title=f"Preprint number {i}")
    monkeypatch.setattr(pp, "CHUNK", 2)
    monkeypatch.setattr(pc, "version_in_use", lambda cfg, conn: V)
    monkeypatch.setattr(pc, "wanted_by", lambda *a: None)
    stats, gave_way, done, total = pc.run_catchup(cfg, conn, [], _finder(_BudgetAfter(1)), None, lambda s: None)
    assert stats.stopped and stats.checked == 2 and (done, total) == (2, 5) and gave_way is None
    stats, _, done, total = pc.run_catchup(cfg, conn, [], _finder(), None, lambda s: None)
    assert not stats.stopped and stats.checked == 3 and (done, total) == (5, 5)
    assert pc._state(conn)["preprints"] == 5 and pc._state(conn)["passes"] == 2


def test_the_catch_up_gives_way_and_honours_its_limit(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    for i in range(5):
        _preprint(conn, f"10.1101/p{i}", title=f"Preprint number {i}")
    monkeypatch.setattr(pp, "CHUNK", 2)
    monkeypatch.setattr(pc, "version_in_use", lambda cfg, conn: V)
    monkeypatch.setattr(pc, "wanted_by", lambda *a: "pid 1 discovery run")
    stats, gave_way, done, _ = pc.run_catchup(cfg, conn, [], _finder(), 4, lambda s: None)
    assert gave_way == "pid 1 discovery run" and stats.checked == 2 and done == 2
    monkeypatch.setattr(pc, "wanted_by", lambda *a: None)
    stats, _, done, _ = pc.run_catchup(cfg, conn, [], _finder(), 1, lambda s: None)
    assert stats.checked == 1 and done == 3


def test_the_command_status_and_dry_run_send_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _preprint(conn, "10.48550/arxiv.2109.01278", work_type="preprint")
    conn.close()
    lines = []
    monkeypatch.setattr(pc, "version_in_use", lambda cfg, conn: V)
    monkeypatch.setattr(pc, "say", lambda line, out=None: lines.append(line))
    monkeypatch.setattr(pc, "finder_for", lambda cfg: pytest.fail("no network"))
    args = SimpleNamespace(what="published", limit=None, preprints_status=True, dry_run=False, run_id="r")
    assert pc.preprints_command(cfg, [], args, None, lambda: "budget") == 0
    assert lines[0] == "preprints: 0 of 1 looked up (0.0%)"
    lines.clear()
    dry = SimpleNamespace(**{**vars(args), "preprints_status": False, "dry_run": True})
    assert pc.preprints_command(cfg, [], dry, None, lambda: "budget") == 0
    assert lines[0].startswith("discovery preprints published (dry run): 1 preprints above the bar or in the "
                               "library never looked up")
    assert "arXiv: 1 IDs" in lines[1]


# Which preprints are looked up: above the bar under the score in use, or in the library

def test_only_above_bar_and_library_preprints_are_looked_up(tmp_path):
    conn = _store(tmp_path)
    above = _preprint(conn, "10.1101/above", title="Above")
    below = _preprint(conn, "10.1101/below", title="Below", above=False)
    unscored = upsert(conn, Candidate("Unscored", doi="10.1101/unscored", authors=({"family": "Roe"},),
                                      work_type="posted-content", is_preprint=True), "preprint", "x", "run-1", NOW)
    lib = _preprint(conn, "10.1101/lib", title="In the library", above=False)
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (lib,))
    conn.commit()
    assert {r["cand_id"] for r in pp.new_due(conn, "run-1", version=V)} == {above, lib}
    assert pp.new_below_bar(conn, "run-1", version=V) == 2            # the below-bar one and the unscored one
    assert {r["cand_id"] for r in pp.new_due(conn, "run-1")} == {lib}  # no score in use: library ones only
    assert {r["cand_id"] for r in pp.catchup_due(conn, version=V)} == {above, lib}
    assert pp.all_preprints(conn, version=V) == 2
    # Left out, it stays never looked up: once a later score lifts it above the bar, it is taken.
    _run(conn, _finder(), pp.new_due(conn, "run-1", version=V))
    assert conn.execute("SELECT published_checked_at FROM candidates WHERE cand_id = ?", (below,)).fetchone()[0] is None
    _score(conn, below, True)
    assert [r["cand_id"] for r in pp.new_due(conn, "run-1", version=V)] == [below]
    assert unscored not in {r["cand_id"] for r in pp.catchup_due(conn, version=V)}


def test_the_run_line_says_how_many_were_skipped_below_the_bar(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _preprint(conn, "10.1101/a", title="Preprint a")
    _preprint(conn, "10.1101/b", title="Preprint b", above=False)
    monkeypatch.setattr(command, "finder_for", lambda cfg: _finder())
    counts = {}
    lines = command._preprint_step(cfg, conn, [], "run-1", NOW, frozenset(), False, counts, V)
    assert lines[0].startswith("Preprints first seen this run: 1 above the bar or in the library looked up "
                               "(1 below the bar skipped); found")
    assert counts["new"]["below_bar"] == 1


def test_what_the_lookup_creates_is_scored_in_the_same_run(tmp_path, monkeypatch):
    from zotwise.discovery.rescore import rescore
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    monkeypatch.setattr(urllib.request, "urlopen", FakeWeb({"api.openalex.org": _oa}))
    stats = pf.score_candidates(cfg, conn, LIBRARY, None, NOW, FakeFactory())
    pre = _preprint(conn, "10.1101/2021.07.13.452154", title="Antibody capture on protein A resins")
    _score(conn, pre, True)
    conn.execute("UPDATE scores SET model_version = ? WHERE cand_id = ?", (stats.bar.model_version, pre))
    conn.commit()
    biorxiv = FakeJson({"https://api.biorxiv.org/details/biorxiv/10.1101/2021.07.13.452154": {"collection": [
        {"version": "1", "published": PUBLISHED}]}})
    found = _run(conn, _finder(_published_oa(), biorxiv=biorxiv),
                 pp.new_due(conn, "run-1", version=stats.bar.model_version))
    new = list(found.published)
    assert new and found.created + found.merged == 1
    assert rescore(cfg, conn, LIBRARY, None, NOW, FakeFactory(), new, stats.bar, None, frozenset()) == len(set(new))
    for cid in new:
        assert conn.execute("SELECT COUNT(*) FROM scores WHERE cand_id = ? AND model_version = ?",
                            (cid, stats.bar.model_version)).fetchone()[0] == 1


def test_the_run_step_rechecks_only_on_sunday_and_not_after_a_stop(tmp_path, monkeypatch):

    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    _preprint(conn, "10.1101/new", title="A new preprint")
    old = _preprint(conn, "10.1101/old", title="An old preprint", run_id="run-0", pub_date="2026-01-01")
    conn.execute("UPDATE candidates SET published_checked_at = ? WHERE cand_id = ?",
                 ((NOW - timedelta(days=40)).isoformat(), old))
    conn.commit()
    monkeypatch.setattr(command, "finder_for", lambda cfg: _finder())
    counts = {}
    lines = command._preprint_step(cfg, conn, [], "run-1", NOW, frozenset(), False, counts, V)
    assert counts["new"]["checked"] == 1 and "recheck" not in counts and len(lines) == 1
    _preprint(conn, "10.1101/new2", title="Another new preprint", run_id="run-2")
    counts = {}
    lines = command._preprint_step(cfg, conn, [], "run-2", NOW, frozenset(), True, counts, V)
    assert counts["new"]["checked"] == 1 and counts["recheck"]["checked"] == 1
    assert lines[1].startswith("Preprints rechecked (last looked up over 30 days ago): 1 looked up")
    monkeypatch.setattr(command, "finder_for", lambda cfg: _finder(FakeOpenAlex(budget=True)))
    _preprint(conn, "10.1101/new3", title="A third new preprint", run_id="run-3")
    counts = {}
    lines = command._preprint_step(cfg, conn, [], "run-3", NOW, frozenset(), True, counts, V)
    assert lines[-1] == "Preprint recheck skipped: the lookup above stopped early" and "recheck" not in counts


def test_preprints_status_has_its_own_flag():
    # `preprints published --status` and `alerts rematch --status` are two commands' own flags; neither is read
    # through the other's.
    from zotwise.discovery.args import parse
    pre = parse(["preprints", "published", "--status"])
    assert pre.preprints_status is True and pre.rematch_status is False
    rem = parse(["alerts", "rematch", "--status"])
    assert rem.rematch_status is True and rem.preprints_status is False


def test_the_rematch_flag_does_not_ask_for_the_preprints_status(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    monkeypatch.setattr(pc, "_status", lambda cfg, out: pytest.fail("not the status"))
    monkeypatch.setattr(pc, "_dry_run", lambda cfg, args, out: 0)
    args = SimpleNamespace(what="published", limit=None, rematch_status=True, preprints_status=False,
                           dry_run=True, run_id="r")
    assert pc.preprints_command(cfg, [], args, None, lambda: "budget") == 0
