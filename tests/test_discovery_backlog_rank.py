"""`discovery backlog rank`."""

import dataclasses
import io
import json
import urllib.request

from zotwise.discovery import command
from zotwise.discovery.backlog.rank import rank, rank_lines
from zotwise.discovery.store import Candidate, upsert
from zotwise.net.services import openalex_client

from discovery_fakes import KEY, FakeWeb, openalex_page
from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, NOW, _cfg, _store


def _seed(conn):
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES '
                 "('backlog-1', 'backlog', 't', 't', 'ok', '{}')")
    ids = {}
    for i, (title, abstract) in enumerate((("Protein A capture of antibodies", "Binding capacity and yields."),
                                           ("Depth filtration of harvest", None),
                                           ("Nanofiltration of parvovirus", "Retention under pressure."))):
        ids[title] = upsert(conn, Candidate(title, doi=f"10.6/b{i}", abstract=abstract,
                                            abstract_source="crossref" if abstract else None,
                                            authors=({"family": "Lee"},)), "scholar_alert", f"m{i}", "backlog-1", NOW)
    ids["dataset"] = upsert(conn, Candidate("A dataset of resins", doi="10.6/ds", abstract="Data.",
                                            abstract_source="crossref", work_type="dataset"),
                            "scholar_alert", "m9", "backlog-1", NOW)
    ids["weekly"] = upsert(conn, Candidate("Ion exchange polishing", doi="10.6/w", abstract="Polishing.",
                                           abstract_source="crossref"), "journal", "0021-9673", "r", NOW)
    conn.commit()
    return ids


def test_rank_scores_only_backlog_candidates_not_cut_ones_and_rerun_scores_nothing(tmp_path):
    cfg = dataclasses.replace(_cfg(tmp_path), discovery_cuts=("types",))
    conn = _store(cfg)
    ids = _seed(conn)
    report = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    scored = {int(r[0]) for r in conn.execute("SELECT cand_id FROM scores")}
    assert scored == {ids["Protein A capture of antibodies"], ids["Depth filtration of harvest"],
                      ids["Nanofiltration of parvovirus"]}
    assert report.candidates == 4 and report.scored_now == 3 and report.title_only == 1
    assert report.left == 3 and len(report.deciles) == 9
    text = "\n".join(rank_lines(report))
    assert "backlog rank: 4 backlog-only candidates; scored now 3" in text and "Left to triage: 3" in text
    assert "types (removes 1)" in text
    again = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    assert again.scored_now == 0 and again.left == 3


def test_rank_command_runs_without_the_network_under_no_enrich(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _seed(conn)
    conn.close()
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": LIBRARY}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    code = command.discovery_main(["backlog", "rank", "--no-enrich"], out, factory=FakeFactory())
    assert code == 0, out.getvalue()
    assert "Enrichment skipped (--no-enrich)" in out.getvalue() and "scored now 4" in out.getvalue()


def _blank(conn) -> int:
    """A backlog member with no text: nothing to embed."""
    cur = conn.execute("INSERT INTO candidates (title, doi, in_library, authors) VALUES ('', '10.6/blank', 0, '[]')")
    blank = int(cur.lastrowid)
    conn.execute("INSERT INTO sightings (cand_id, feed, detail, first_seen, run_id) VALUES (?,?,?,?,?)",
                 (blank, "scholar_alert", "m8", NOW.isoformat(), "backlog-1"))
    conn.commit()
    return blank


def _no_work_found(monkeypatch) -> None:
    # OpenAlex knows none of the DOIs: enrichment runs and gains nothing.
    monkeypatch.setattr(urllib.request, "urlopen", FakeWeb({"api.openalex.org": lambda path, params: openalex_page([])}))


def test_rank_marks_the_members_it_tried_and_could_not_score_under_its_version(tmp_path, monkeypatch):
    # A member with no text cannot be embedded, so the rank leaves it unscored. The rank says it tried it, under
    # the version it scored under, so triage counts it as could not be scored instead of waiting for it forever.
    from zotwise.discovery.backlog.windows import unscored_marks
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    ids = _seed(conn)
    blank = _blank(conn)
    _no_work_found(monkeypatch)
    report = rank(conn, cfg, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    version = report.stats.bar.model_version
    assert unscored_marks(conn, version) == {blank}
    assert not set(ids.values()) & unscored_marks(conn, version)
    assert unscored_marks(conn, "cold-other-0000abcd") == set()
    assert "could not be scored 1" in "\n".join(rank_lines(report))
    # A window over the members' messages takes the rank's version as its own, so the member counts as could not
    # be scored there (not waiting), and the window can finish.
    from zotwise.discovery.backlog.windows import normalize, open_window, ranked_version, unscored_split
    for i in (0, 1, 2, 8, 9):
        conn.execute("INSERT OR IGNORE INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?,?,?,?)",
                     (f"m{i}", "a", "parsed", "2026-03-10T08:00:00+00:00"))
    w = open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    assert ranked_version(conn, w, set()) == version
    assert unscored_split(conn, w, version, set()) == (0, 1)


def test_a_rank_without_enrichment_marks_nothing_and_says_why(tmp_path, monkeypatch):
    # Under --no-enrich no member is marked: only a rank that enriched first records what it could not score. The
    # line names the cause as it is (no title to embed; enrichment fills abstracts, never a title).
    from zotwise.discovery.backlog.windows import normalize, open_window, unscored_marks, unscored_split
    cfg = _cfg(tmp_path)
    conn = _store(cfg)
    _seed(conn)
    blank = _blank(conn)
    report = rank(conn, cfg, LIBRARY, None, NOW, FakeFactory())
    version = report.stats.bar.model_version
    assert unscored_marks(conn, version) == set()
    text = "\n".join(rank_lines(report))
    assert "could not be scored" not in text, text
    assert "not scored 1 (no title to embed; the next rank with enrichment marks them)" in text, text
    for i in (0, 1, 2, 8, 9):
        conn.execute("INSERT OR IGNORE INTO alert_messages (msg_uid, account, status, alert_date) VALUES (?,?,?,?)",
                     (f"m{i}", "a", "parsed", "2026-03-10T08:00:00+00:00"))
    w = open_window(conn, *normalize("2026-03", "2026-03"), NOW)
    # The member still waits in its window: not counted as could not be scored.
    assert unscored_split(conn, w, version, set())[1] == 0
    # The enriching rank then marks it.
    _no_work_found(monkeypatch)
    rank(conn, cfg, LIBRARY, openalex_client(KEY), NOW, FakeFactory())
    assert unscored_marks(conn, version) == {blank}
