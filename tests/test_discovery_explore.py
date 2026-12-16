"""`discovery explore`: seeds, the estimate, the pull and score, the note, triage gating, list and show."""

import contextlib
import io
import json
import urllib.request
from dataclasses import replace
from datetime import date, datetime, timezone

import pytest

from zotwise.discovery import command
from zotwise.discovery.explore import fetch
from zotwise.discovery.explore.estimate import Options, estimate, lines
from zotwise.discovery.explore.note import note_path, write_note
from zotwise.discovery.explore.seeds import from_collection, from_recent
from zotwise.discovery.explore.tables import ExploreRun, ensure, get_run, kept_ids, save_run
from zotwise.discovery.explore.triage import Gate, chunks, explore_rows, weekly_window
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.store import Candidate, WEEKLY_SIGHTING, open_store, store_path, upsert
from zotwise.net import reset_hosts
from zotwise.net.services import openalex_client

from discovery_fakes import FakeWeb, openalex_page, openalex_work
from related_fakes import FakeFactory
from test_discovery_prefilter import LIBRARY, _cfg

NOW = datetime(2026, 12, 13, 12, tzinfo=timezone.utc)
COLLECTIONS = [{"key": "MM", "name": "Multimodal", "parent_key": None},
               {"key": "MMS", "name": "Imaging", "parent_key": "MM"},
               {"key": "REF", "name": "Reference", "parent_key": None},
               {"key": "OTHER", "name": "Other", "parent_key": None}]


def _items():
    """Library papers 0 to 5: 0 and 1 in Multimodal, 2 in its sub-collection, 3 a book there, 4 a Reference
    paper there, 5 elsewhere."""
    out = []
    for i, item in enumerate(LIBRARY):
        item = dict(item, item_type="journalArticle", date_added=f"2026-12-{10 - i:02d}T09:00:00Z")
        item["collections"] = [["MM"], ["MM"], ["MMS"], ["MM"], ["MM", "REF"], ["OTHER"]][i]
        if i == 3:
            item["item_type"] = "book"
        if i == 4:
            item["reference"] = True
        out.append(item)
    return out


@pytest.fixture(autouse=True)
def _no_waiting():
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    yield
    reset_hosts()


def test_collection_seeds_follow_the_seed_rule_and_include_sub_collections():
    s = from_collection(_items(), COLLECTIONS, "Multimodal", ["Reference"])
    assert [x.doi for x in s.seeds] == ["10.5/lib0", "10.5/lib1", "10.5/lib2"]
    # One item is not a journal article; one sits in the Reference collection too, which a theme target skips.
    assert sorted(x.skipped or "" for x in s.skipped) == ["Reference", "not a journal article"]
    assert not s.reference_named
    ref = from_collection(_items(), COLLECTIONS, "Reference", ["Reference"])
    assert ref.reference_named and [x.doi for x in ref.seeds] == ["10.5/lib4"]


def test_recent_seeds_are_the_last_days_additions():
    s = from_recent(_items(), COLLECTIONS, 2, date(2026, 12, 10))
    assert [x.doi for x in s.seeds] == ["10.5/lib0", "10.5/lib1", "10.5/lib2"]


def _oa(counts):
    """OpenAlex: library lookups give W90i; a count request answers counts[id]; a citers pull gives one work."""
    def answer(path, params):
        flt = params.get("filter", "")
        if flt.startswith("doi:"):
            return openalex_page([openalex_work(f"W90{d[-1]}", d) for d in flt[4:].split("|")])
        if flt.startswith("cites:"):
            wid = flt.split(",")[0][6:]
            if params.get("per-page") == "1":
                return {"meta": {"count": counts.get(wid, 0)}, "results": []}
            return openalex_page([openalex_work(f"W1{wid}", f"10.9/{wid.lower()}", title=f"Citing {wid} protein")])
        return openalex_page([])
    return answer


def _setup(tmp_path, monkeypatch, counts):
    cfg = _cfg(tmp_path, _items())
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": _items(), "collections": COLLECTIONS}),
                                                       encoding="utf-8")
    web = FakeWeb({"api.openalex.org": _oa(counts)})
    monkeypatch.setattr(urllib.request, "urlopen", web)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    return cfg, web


def test_estimate_counts_each_seed_once_and_marks_classics(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 40, "W901": 5000, "W902": 3})
    conn = open_store(store_path(cfg.data_dir))
    ensure(conn)
    seeds = from_collection(_items(), COLLECTIONS, "Multimodal", ["Reference"])
    est = estimate(conn, openalex_client(cfg.openalex_api_key), seeds, Options(2, 1000), NOW, None, False)
    assert est.requests == 3 and [c.citers for c in est.counts] == [40, 5000, 3]
    assert [c.seed.doi for c in est.classics] == ["10.5/lib1"]
    assert est.citers == 43 and est.similar_bound == 1500 and est.total_bound == 1543
    text = "\n".join(lines(est, 1000))
    assert "Classics (more than 1,000 citers" in text and "Skipped items:" in text
    assert "Over explore_max_papers (1,000)" in text and "--no-citers" in text
    no_citers = estimate(conn, openalex_client(cfg.openalex_api_key), seeds, Options(2, 1000, no_citers=True), NOW,
                         None, False)
    assert no_citers.requests == 0 and no_citers.citers == 0


def _similar(eng, doi, title, since, until, result, stats, secret):
    result.add(Candidate(f"Similar to {doi} chromatography", doi=f"10.8/{doi[-4:]}", authors=({"family": "Ng"},)),
               doi)
    return 1


def _main(argv, factory=None):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = command.discovery_main(argv, out, factory=factory or FakeFactory())
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def test_explore_estimate_only_pulls_nothing(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 40})
    code, text = _main(["explore", "--collection", "Multimodal", "--estimate"])
    assert code == 0, text
    assert "estimate only" in text and "Run name: Multimodal 2026-" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM explore_papers").fetchone()[0] == 0
    # What it does store: each seed's OpenAlex ID from the lookup, so the next run need not ask again; no run row.
    ids = dict(conn.execute("SELECT doi, openalex_id FROM library_topics WHERE openalex_id IS NOT NULL"))
    assert set(ids) == {"10.5/lib0", "10.5/lib1", "10.5/lib2"} and all(ids.values()), ids
    assert conn.execute("SELECT COUNT(*) FROM explore_runs").fetchone()[0] == 0


def test_explore_stops_over_the_max_without_yes(tmp_path, monkeypatch):
    cfg, _ = _setup(tmp_path, monkeypatch, {"W900": 40})
    small = replace(cfg, explore_max_papers=1000)       # the bound is 3 seeds x 500 similar + 40 citers
    monkeypatch.setattr(command, "load_config", lambda: small)
    code, text = _main(["explore", "--collection", "Multimodal"])
    assert code == 1 and "pass --yes to pull them" in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM explore_runs").fetchone()[0] == 0


def test_explore_pull_scores_writes_the_note_and_repeats_pull_only_what_is_new(tmp_path, monkeypatch):
    cfg, web = _setup(tmp_path, monkeypatch, {"W900": 4, "W901": 5000, "W902": 2})
    monkeypatch.setattr(fetch, "similar_one", _similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    code, text = _main(["explore", "--collection", "Multimodal", "--name", "MM"])
    assert code == 0, text
    conn = open_store(store_path(cfg.data_dir))
    run = get_run(conn, "MM")
    assert run is not None and run.note_file and run.counts["classics"] == ["10.5/lib1"]
    papers = conn.execute("SELECT seed_doi, source FROM explore_papers WHERE name = 'MM' ORDER BY 1, 2").fetchall()
    # The classic's citers are not pulled; its similar papers are.
    assert [tuple(p) for p in papers] == [("10.5/lib0", "citers"), ("10.5/lib0", "similar"),
                                         ("10.5/lib1", "similar"), ("10.5/lib2", "citers"),
                                         ("10.5/lib2", "similar")]
    # Explore papers never become weekly papers.
    assert conn.execute(f"SELECT COUNT(*) FROM candidates c WHERE {WEEKLY_SIGHTING}").fetchone()[0] == 0
    scored = conn.execute("SELECT COUNT(DISTINCT cand_id) FROM scores").fetchone()[0]
    assert scored >= 1
    note = cfg.vault_root / run.note_file
    body = note.read_text(encoding="utf-8")
    assert "Classics (citers skipped)" in body
    seeds = {r[0]: r[1] for r in conn.execute("SELECT doi, classic FROM explore_seeds WHERE name = 'MM'")}
    assert seeds["10.5/lib1"] == 1 and seeds["10.5/lib0"] == 0
    conn.close()
    # Again the same day: every seed was asked through today, so nothing more is pulled.
    web.requests.clear()
    code, text = _main(["explore", "--collection", "Multimodal", "--name", "MM"])
    assert code == 0, text
    assert not any(p.get("filter", "").startswith("cites:") and p.get("per-page") != "1"
                   for p in web.params_of("api.openalex.org"))
    code, text = _main(["explore", "list"])
    assert code == 0 and "MM" in text
    code, text = _main(["explore", "show", "MM"])
    assert code == 0 and "10.5/lib1" in text


def test_a_name_taken_by_another_target_is_refused(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {})
    monkeypatch.setattr(fetch, "similar_one", _similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    assert _main(["explore", "--collection", "Multimodal", "--name", "X", "--no-citers"])[0] == 0
    code, text = _main(["explore", "--collection", "Other", "--name", "X"])
    assert code == 2 and "exists for the collection Multimodal" in text


def test_target_options_are_checked(tmp_path, monkeypatch):
    _setup(tmp_path, monkeypatch, {})
    assert _main(["explore"])[0] == 2
    assert _main(["explore", "--collection", "Multimodal", "--recent", "3"])[0] == 2
    assert _main(["explore", "--recent", "3", "--all-citers", "--no-citers"])[0] == 2
    assert _main(["explore", "show"])[0] == 2
    code, text = _main(["explore", "--collection", "Nope"])
    assert code == 2


def _run_with_papers(cfg):
    conn = open_store(store_path(cfg.data_dir))
    ensure(conn)
    ensure_tables(conn)
    save_run(conn, ExploreRun("R", "collection:Multimodal", NOW.isoformat(), 2, {}, "explore-1", None, {}))
    conn.execute("INSERT INTO explore_seeds (name, doi, title, item_key, collections, reference, classic, citers, "
                 "skipped, pulled) VALUES ('R', '10.5/lib0', 'Seed zero', 'K0', '[\"Multimodal\"]', 0, 0, 2, NULL, 2)")
    ids = []
    for i, score in enumerate((0.9, 0.5, 0.1)):
        cid = upsert(conn, Candidate(f"Paper {i}", doi=f"10.7/{i}", authors=({"family": "Lee"},)), "citation",
                     "10.5/lib0", "explore-1", NOW)
        conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES "
                     "('R', ?, '10.5/lib0', 'citers', ?)", (cid, "classic's citers" if i == 2 else None))
        conn.execute("INSERT INTO scores (cand_id, model_version, score, above_bar, scored_at) VALUES (?,?,?,?,?)",
                     (cid, "v1", score, 1, NOW.isoformat()))
        ids.append(cid)
    conn.commit()
    return conn, ids


def test_triage_rows_are_kept_papers_above_the_bar_highest_first(tmp_path):
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    rows = explore_rows(conn, "R", "v1", "h", set())
    assert [int(r["cand_id"]) for r in rows] == ids[:2]
    assert kept_ids(conn, "R") == sorted(ids[:2])
    assert [len(c) for c in chunks(list(range(250)))] == [100, 100, 50]


def test_note_keeps_text_outside_the_block_and_ticked_lines(tmp_path):
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    conn.execute("INSERT INTO triage (cand_id, verdict, reason, hubs, model, prompt_hash, time) "
                 "VALUES (?, 'read', 'On point.', '[]', 'm', 'h', 't')", (ids[0],))
    run = get_run(conn, "R")
    rel = write_note(cfg, conn, run, "v1", date(2026, 12, 13))
    path, rel2 = note_path(cfg, "R")
    assert rel == rel2 and "/Explore/" in rel
    text = path.read_text(encoding="utf-8")
    assert f"<!-- cand_id: {ids[0]} -->" in text and "Seed zero" in text
    ticked = text.replace("- [ ] ", "- [x] ", 1)
    path.write_text("My own words.\n\n" + ticked + "\nMore of mine.\n", encoding="utf-8")
    write_note(cfg, conn, run, "v1", date(2026, 12, 14))
    again = path.read_text(encoding="utf-8")
    assert again.startswith("My own words.") and again.rstrip().endswith("More of mine.")
    assert "- [x] " in again


def test_gate_keeps_the_weekly_window_free_and_gives_way(tmp_path):
    cfg = _cfg(tmp_path)
    run = cfg.weekly_run
    # A moment inside the window: the weekly start itself, on its weekday.
    start = datetime(2026, 12, 6, run.hour, run.minute).astimezone()
    while (start.weekday() + 1) % 7 != run.weekday_number % 7:
        start = start.replace(day=start.day + 1)
    assert weekly_window(cfg, start) is not None
    outside = start.replace(hour=(run.hour + 13) % 24)
    gate = Gate(cfg, lambda: None, lambda: outside)
    assert gate.stop() is None
    gate = Gate(cfg, lambda: "weekly run", lambda: start)
    assert "weekly run's window" in (gate.stop() or "")


def test_explore_notes_sit_inside_the_discovery_folder(tmp_path):
    # The discovery folder is kept apart from every other note folder, so its Explore folder is too.
    cfg = _cfg(tmp_path)
    path, rel = note_path(cfg, "Look-back, Nov to Dec 2026")
    assert path.parent == cfg.vault_root / cfg.discovery_dir / "Explore"
    assert path.name == "Look-back, Nov to Dec 2026.md"
    assert note_path(cfg, "a/b: c")[0].parent == path.parent


def test_an_explore_listing_is_never_an_unsaved_negative(tmp_path):
    from datetime import timedelta
    from zotwise.discovery.labels import sync_labels
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    long_ago = (NOW - timedelta(days=60)).date().isoformat()
    conn.execute("INSERT INTO shown (cand_id, note_date, section, doi, note_file) VALUES (?, ?, 'explore', '10.7/0', "
                 "'Discovery/Explore/R.md')", (ids[0], long_ago))
    conn.commit()
    sync_labels(conn, [], NOW)
    assert conn.execute("SELECT COUNT(*) FROM labels WHERE cand_id = ?", (ids[0],)).fetchone()[0] == 0


def test_explore_ticks_are_read_from_explore_notes(tmp_path):
    from zotwise.discovery.adds.ticks import read_ticks
    cfg = _cfg(tmp_path)
    folder = cfg.vault_root / cfg.discovery_dir
    (folder / "Explore").mkdir(parents=True)
    (folder / "Explore" / "R.md").write_text("- [x] A paper <!-- cand_id: 7 -->\n- [ ] B <!-- cand_id: 8 -->\n",
                                             encoding="utf-8")
    assert [t.cand_id for t in read_ticks(folder)] == [7]


def _stored_run(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    conn.execute("INSERT INTO triage (cand_id, verdict, reason, hubs, model, prompt_hash, time) "
                 "VALUES (?, 'read', 'On point.', '[]', 'm', 'h', 't')", (ids[0],))
    # The note follows the bar in use, as triage does: the stored scores are under v1.
    conn.execute("INSERT INTO bars (model_version, kind, bar_title_abstract, bar_title_only, n_title_abstract, "
                 "n_title_only, computed_at) VALUES ('v1', 'cold', 0.3, 0.3, 5, 5, ?)",
                 (NOW.isoformat(),))
    conn.commit()
    conn.close()
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": _items(), "collections": COLLECTIONS}),
                                                       encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(urllib.request, "urlopen", FakeWeb({}))
    return cfg, ids


def test_explore_note_writes_the_note_from_the_store_and_keeps_ticks(tmp_path, monkeypatch):
    cfg, ids = _stored_run(tmp_path, monkeypatch)
    path, _ = note_path(cfg, "R")
    code, text = _main(["explore", "note", "R"])
    assert code == 0, text
    first = path.read_text(encoding="utf-8")
    assert f"<!-- cand_id: {ids[0]} -->" in first
    path.write_text("Mine.\n\n" + first.replace("- [ ] ", "- [x] ", 1), encoding="utf-8")
    code, text = _main(["explore", "note", "R"])
    assert code == 0, text
    again = path.read_text(encoding="utf-8")
    assert again.startswith("Mine.") and "- [x] " in again
    assert "Explore/" in text


def test_explore_note_dry_run_writes_nothing(tmp_path, monkeypatch):
    cfg, ids = _stored_run(tmp_path, monkeypatch)
    path, rel = note_path(cfg, "R")
    code, text = _main(["explore", "note", "R", "-n"])
    assert code == 0, text
    assert not path.exists() and rel in text
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM shown").fetchone()[0] == 0


def test_explore_note_names_an_unknown_run_and_needs_a_name(tmp_path, monkeypatch):
    _stored_run(tmp_path, monkeypatch)
    assert _main(["explore", "note", "Nope"])[0] == 2
    assert _main(["explore", "note"])[0] == 2


def test_explore_note_waits_for_no_one_when_the_discovery_lock_is_held(tmp_path, monkeypatch):
    from zotwise.lock import DISCOVERY, locks
    cfg, _ = _stored_run(tmp_path, monkeypatch)
    with locks(cfg.data_dir, (DISCOVERY,), "someone else", lambda m: None):
        code, text = _main(["explore", "note", "R"])
    assert code == 5, text
    assert not note_path(cfg, "R")[0].exists()


def test_a_failed_source_is_named_and_the_counts_are_what_was_stored(tmp_path, monkeypatch):
    from zotwise.net.http import NetworkError
    cfg, _ = _setup(tmp_path, monkeypatch, {"W900": 4, "W901": 5000, "W902": 2})

    def similar(eng, doi, title, since, until, result, stats, secret):
        if doi == "10.5/lib0":
            raise NetworkError("PubMed did not answer", outage=True)
        return _similar(eng, doi, title, since, until, result, stats, secret)

    monkeypatch.setattr(fetch, "similar_one", similar)
    monkeypatch.setattr(fetch.LazyEngine, "get", lambda self: object())
    code, text = _main(["explore", "--collection", "Multimodal", "--name", "MM"])
    conn = open_store(store_path(cfg.data_dir))
    counts = json.loads(conn.execute("SELECT counts FROM runs WHERE kind = 'explore'").fetchone()[0])
    stored = {s: n for s, n in conn.execute("SELECT source, COUNT(*) FROM explore_papers WHERE name = 'MM' "
                                            "GROUP BY source")}
    # The seed's citers were stored before its similar call failed: they stay, and are counted.
    assert counts["citers"] == stored["citers"] == 2
    assert counts["similar"] == stored["similar"] == 2
    assert counts["errors"] == ["similar for 10.5/lib0: PubMed did not answer"]
    pulled = {r[0]: r[1] for r in conn.execute("SELECT doi, pulled FROM explore_seeds WHERE name = 'MM'")}
    assert pulled["10.5/lib0"] == 1


def test_the_notes_still_to_triage_is_what_triage_would_take(tmp_path):
    from zotwise.experiment.plan import skill_hash
    from zotwise.discovery.triage.inputs import prompt_hash
    from zotwise.discovery.triage.store import FAILS_TO_GIVE_UP
    from zotwise.discovery.triage.subscription import TRIAGE_SKILL_DIR, skill_version
    cfg = _cfg(tmp_path)
    conn, ids = _run_with_papers(cfg)
    more = []
    for i in (3, 4):
        cid = upsert(conn, Candidate(f"Paper {i}", doi=f"10.7/{i}", authors=({"family": "Lee"},)), "citation",
                     "10.5/lib0", "explore-1", NOW)
        conn.execute("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES "
                     "('R', ?, '10.5/lib0', 'citers', NULL)", (cid,))
        conn.execute("INSERT INTO scores (cand_id, model_version, score, above_bar, scored_at) VALUES (?,?,?,?,?)",
                     (cid, "v1", 0.8, 1, NOW.isoformat()))
        more.append(cid)
    # Paper 1 is in the library, paper 3 failed twice under this prompt, paper 4 is in a batch still out.
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (ids[1],))
    phash = prompt_hash(skill_hash(TRIAGE_SKILL_DIR), skill_version(TRIAGE_SKILL_DIR))
    conn.execute("INSERT INTO triage_failures (cand_id, prompt_hash, fails) VALUES (?, ?, ?)",
                 (more[0], phash, FAILS_TO_GIVE_UP))
    conn.execute("INSERT INTO triage_batches (batch_id, purpose, cand_ids, status) VALUES ('b1', 'triage', ?, "
                 "'submitted')", (f"[{more[1]}]",))
    conn.commit()
    write_note(cfg, conn, get_run(conn, "R"), "v1", date(2026, 12, 13))
    text = note_path(cfg, "R")[0].read_text(encoding="utf-8")
    assert "still to triage 1" in text
