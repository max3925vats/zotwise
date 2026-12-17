"""`zotwise discovery status` on a fake inventory: reads only, creates nothing."""

import dataclasses
import io
import json
from datetime import date

from zotwise.discovery import command
from zotwise.discovery.store import Candidate, open_store, store_path, upsert
from zotwise.discovery.vectors import embed_library

from related_fakes import FakeFactory
from test_discovery_store import T0
from test_discovery_vectors import ITEMS, _cfg


def _run(cfg, monkeypatch) -> str:
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text(json.dumps({"items": ITEMS}), encoding="utf-8")
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.discovery_main(["status"], out) == 0
    return out.getvalue()


def test_status_on_a_fresh_library_creates_nothing(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    text = _run(cfg, monkeypatch)
    today = date.fromtimestamp((cfg.zotero_out_dir / "inventory.json").stat().st_mtime).isoformat()
    assert text.splitlines() == [
        "discovery status",
        f"Zotero snapshot: {today} (the library counts below read it)",
        "Library papers used by discovery: 3 (0 Reference papers left out; 1 without a title)",
        "  with an abstract: 1 (Zotero 1, OpenAlex 0)",
        "  title only: 2",
        "Vectors cached (fake/letters): title and abstract 0 of 1, title only 0 of 3",
        "Candidates in the store: 0",
        "Due for weekly triage: unknown (no store, no bar or no triage tables yet)",
        "Last discovery run: none yet",
        "Reference collections: none (discovery_reference_collections is empty)",
        'Ticked papers: added to "zotwise discovery"; 0 added so far, 0 were in Zotero already',
        "Cuts on: none",
        "Scholar Alerts: off (scholar_imap_user not set)",
        "Backlog and backfill candidates: none",
        "Backfill candidates: none",
        "Score in use: cold (no store yet)",
        "OpenAlex budget left today: unknown (no openalex_api_key in config.toml; add one)",
    ]
    assert not store_path(cfg.data_dir).exists() and not cfg.embeddings_path.exists()
    assert not cfg.refs_dir.exists()


def test_status_counts_vectors_and_candidates(tmp_path, monkeypatch):
    cfg = dataclasses.replace(_cfg(tmp_path), openalex_api_key="KEY")
    embed_library(cfg, ITEMS, FakeFactory())
    conn = open_store(store_path(cfg.data_dir))
    upsert(conn, Candidate("New paper", doi="10.1/n", authors=({"family": "Lee"},)), "journal", "1", "r", T0)
    conn.close()
    lines = _run(cfg, monkeypatch).splitlines()
    assert "Vectors cached (fake/letters): title and abstract 1 of 1, title only 3 of 3" in lines
    assert "Candidates in the store: 1" in lines
    assert "Labels: none yet" in lines
    assert lines[-1] == "OpenAlex budget left today: unknown (no call since the reset at midnight UTC)"
    assert "KEY" not in "\n".join(lines)


def test_status_without_a_model(tmp_path, monkeypatch):
    cfg = dataclasses.replace(_cfg(tmp_path), embedding_model=None)
    assert "Vectors cached: none (embedding_model or embedding_revision not set)" in _run(cfg, monkeypatch)


def test_status_shows_the_budget_the_last_run_saved(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zotwise.discovery.budget_file import save, status_line
    from zotwise.net.hosts import Budget
    cfg = dataclasses.replace(_cfg(tmp_path), openalex_api_key="KEY")
    budget = Budget(limit=10000.0, remaining=9881.0)
    save(cfg.data_dir, budget, datetime(2026, 12, 13, 19, 20, tzinfo=timezone.utc))
    line = status_line(cfg.data_dir, "KEY", datetime(2026, 12, 13, 22, 0, tzinfo=timezone.utc))
    assert line.startswith("OpenAlex budget left today: 9,881 of 10,000 (as of ") and "midnight UTC" in line
    # The next day the reading says nothing about today's budget.
    assert "unknown" in status_line(cfg.data_dir, "KEY", datetime(2026, 12, 14, 1, 0, tzinfo=timezone.utc))
    assert "KEY" not in line


def test_reference_papers_are_counted_apart_from_untitled(tmp_path, monkeypatch):
    from zotwise.discovery.reference import REFERENCE
    cfg = _cfg(tmp_path)
    items = [dict(ITEMS[0], **{REFERENCE: True}), *ITEMS[1:]]
    lines = command.status_lines(cfg, items)
    assert lines[0] == "Zotero snapshot: none (no inventory.json yet)"
    assert lines[1] == "Library papers used by discovery: 2 (1 Reference paper left out; 1 without a title)"


# The counts beside the weekly queue, each pinned to what it counts.

def _rich_store(tmp_path):
    """Six weekly candidates scored under the bar in use (4 and 5 under it), two of them held and in the explore run
    'Look-back'; one explore-only paper; backlog papers, one in the library and one scored only under another
    version; a newer scoring under another version that is not the bar in use."""
    from zotwise.discovery.explore.tables import ensure as ensure_explore
    from triage_fakes import NOW, VERSION, add_candidates, make_config
    cfg = make_config(tmp_path)
    ids = add_candidates(cfg, 6, below=(4, 5))
    conn = open_store(store_path(cfg.data_dir))
    from zotwise.discovery.triage.store import ensure_tables
    ensure_tables(conn)

    def run_row(run_id, kind, counts="{}", start=NOW.isoformat()):
        conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                     (run_id, kind, start, start, "ok", counts))

    def score(cid, version=VERSION, above=1):
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, version, "{}", 0.9, above, "2099-01-01" if version != VERSION
                                              else NOW.isoformat()))

    run_row("run0", "run", json.dumps({"triage": {"code": 3, "stopped": "usage cap: weekly", "triaged": 1,
                                                  "due_after": 2}}))
    for run_id, kind in (("e1", "explore"), ("b1", "backlog")):
        run_row(run_id, kind)
    conn.executemany("INSERT INTO held_for_explore (cand_id, reason, held_at) VALUES (?, 'lookback', 't')",
                     [(ids[3],), (ids[4],)])
    for cid in ids:
        score(cid, "other", 0)            # the newest scoring, under a version that is not in use
    ensure_explore(conn)
    conn.execute("INSERT INTO explore_runs (name, target, created_at, years, options, counts) VALUES "
                 "('Look-back', 'recent:730', '2026-12-13', 2, '{}', '{}')")
    conn.executemany("INSERT INTO explore_papers (name, cand_id, seed_doi, source, dropped) VALUES (?,?,?,?,?)",
                     [("Look-back", ids[3], "s", "citers", None), ("Look-back", ids[4], "s", "citers", None)])
    # A verdict on the held paper under the bar: it must not lower the explore run's count still to triage.
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, model, mode, batch_id, time, "
                 "run_id) VALUES (?,?,?,?,?,?,?,?,?,?)", (ids[4], "h", "not", "r", "[]", "m", "s", "b", "t", "x"))
    e = upsert(conn, Candidate("Explore only", doi="10.7/e"), "citation", "s", "e1", NOW)
    score(e)
    b = upsert(conn, Candidate("Backlog scored", doi="10.7/b"), "scholar_alert", "m", "b1", NOW)
    score(b)
    b2 = upsert(conn, Candidate("Backlog scored elsewhere", doi="10.7/b2"), "scholar_alert", "m2", "b1", NOW)
    score(b2, "other", 1)
    lib = upsert(conn, Candidate("Backlog in library", doi="10.7/l"), "scholar_alert", "m3", "b1", NOW)
    conn.execute("UPDATE candidates SET in_library = 1 WHERE cand_id = ?", (lib,))
    conn.commit()
    conn.close()
    return cfg


def test_status_lines_beside_the_queue_count_what_they_say(tmp_path):
    cfg = _rich_store(tmp_path)
    lines = command.status_lines(cfg, [])
    at = lines.index("Candidates in the store: 10")
    # The candidate lines sit right under their parent; the feed counts are sightings, every run kind.
    assert lines[at + 1] == "  in the library: 1, not in the library: 9"
    assert lines[at + 2] == ("  sightings by feed (all runs; a paper counts once in each feed that saw it): "
                             "citation 1, journal 6, scholar_alert 3")
    # The last real run's outcome in parts, from its triage record.
    assert "Last discovery run, 2026-11-22: feeds ok · triage stopped at 1 of 3 (usage cap: weekly) · no note" \
        in lines
    # Held papers: named by the explore run they became, above the bar in use (not the newest scoring's).
    assert "Held out of weekly triage: 2 (in the explore run 'Look-back' since the migrate; 1 above the bar)" in lines
    assert ("Explore only: 1 (outside the library, seen only by explore runs, not cut; each explore run triages its own)"
            in lines)
    # Triaged counts only among the above-bar papers: the verdict on paper 4 (under the bar) leaves 1 to triage.
    assert "Explore runs waiting for triage: Look-back (1)" in lines
    # Backlog and backfill: outside the library, explore-only apart, scores under the bar in use only.
    assert ("Backlog and backfill candidates (not in the weekly run, outside the library, not cut): 2, scored under "
            "the bar in use 1, triaged 0") in lines
    model = next(i for i, ln in enumerate(lines) if ln.startswith("Cold model "))
    # 8 of the 9 outside the library are scored under the bar in use; 6 above it (papers 0 to 3, the explore one,
    # the backlog one); the one unscored is a backlog paper the weekly run never scores.
    assert lines[model + 1] == ("  candidates scored 8, above the bar 6, unscored 1 (1 the weekly run never scores: "
                                "backlog, backfill or explore only, or no sighting; 0 weekly-scorable)")


def test_the_last_run_without_a_triage_record_counts_its_verdicts(tmp_path):
    from triage_fakes import NOW
    cfg = _rich_store(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("run1", "run", "2026-11-29T06:00:00+00:00", None, "ok", "{}"))
    conn.execute("INSERT INTO triage (cand_id, prompt_hash, verdict, reason, hubs, model, mode, batch_id, time, "
                 "run_id) VALUES (1, 'h', 'read', 'r', '[]', 'm', 's', 'b', ?, 'run1')", (NOW.isoformat(),))
    conn.commit()
    conn.close()
    lines = command.status_lines(cfg, [])
    # Nothing holds its lock: the run stopped before triage wrote its record.
    assert "Last discovery run, 2026-11-29: feeds ok · triage stopped (1 triaged) · no note" in lines


def test_the_alerts_line_is_on_only_with_the_feed_and_counts_unmatched_and_ignored(tmp_path):
    from dataclasses import replace
    from zotwise.discovery.alerts.command import status_line
    from triage_fakes import make_config
    cfg = replace(make_config(tmp_path), scholar_imap_user="someone")
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT INTO alert_messages (msg_uid, account, status) VALUES ('m', 'a1', 'parsed')")
    conn.executemany("INSERT INTO alert_listings (msg_uid, idx, match) VALUES ('m', ?, ?)",
                     [(0, "doi_in_url"), (1, "unmatched"), (2, "ignored"), (3, "ignored"), (4, None)])
    conn.commit()
    assert status_line(cfg, conn) == ("Scholar Alerts: on; 1 messages cached (0 unparsed), 5 listings (matched 1, "
                                      "unmatched 1, ignored 2, not matched yet 1)")
    off = replace(cfg, discovery_feeds=("journal",))
    assert status_line(off, conn).startswith("Scholar Alerts: off (scholar_alert is not in discovery_feeds); ")


def test_the_backlog_and_backfill_lines_leave_out_cut_papers_and_count_under_the_bar_in_use(tmp_path):
    from triage_fakes import NOW, VERSION
    cfg = dataclasses.replace(_rich_store(tmp_path), discovery_cuts=("retracted",))
    conn = open_store(store_path(cfg.data_dir))
    conn.execute('INSERT INTO runs (run_id, kind, start, "end", outcome, counts) VALUES (?,?,?,?,?,?)',
                 ("f1", "backfill", NOW.isoformat(), NOW.isoformat(), "ok", "{}"))
    in_use = upsert(conn, Candidate("Backfill scored", doi="10.8/a"), "journal", "f", "f1", NOW)
    elsewhere = upsert(conn, Candidate("Backfill scored elsewhere", doi="10.8/b"), "journal", "f2", "f1", NOW)
    cut = upsert(conn, Candidate("Backfill retracted", doi="10.8/c"), "journal", "f3", "f1", NOW)
    for cid, version in ((in_use, VERSION), (elsewhere, "other"), (cut, VERSION)):
        conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", (cid, version, "{}", 0.9, 1, NOW.isoformat()))
    # The backlog paper scored under the bar in use, and one backfill paper, are retracted: the cut removes them.
    backlog = conn.execute("SELECT cand_id FROM candidates WHERE doi = '10.7/b'").fetchone()[0]
    conn.executemany("UPDATE candidates SET retracted = 1 WHERE cand_id = ?", [(backlog,), (cut,)])
    conn.commit()
    conn.close()
    lines = command.status_lines(cfg, [])
    # Backlog and backfill together: 2 backlog and 3 backfill outside the library, less the 2 cut.
    assert ("Backlog and backfill candidates (not in the weekly run, outside the library, not cut): 3, scored "
            "under the bar in use 1, triaged 0") in lines
    # Backfill alone: the one scored under another version is not counted as scored.
    assert ("Backfill candidates (not in the weekly run, outside the library, not cut): 2, scored under the bar "
            "in use 1, triaged 0") in lines


# The model heading: the bar in use, learned or cold, and whether it is for the current library vectors.

def _bars_for_library(tmp_path, other_day=1):
    """A library embedded, a cold bar for its vectors (computed 2026-12-05), and a cold bar for another vector set
    computed on `other_day` of December; one candidate scored above the first and under the second."""
    from datetime import datetime, timezone
    from zotwise.discovery.bars import Bar, _insert
    from zotwise.discovery.score import keys_hash
    from zotwise.discovery.vectors import library_matrices
    cfg = _cfg(tmp_path)
    embed_library(cfg, ITEMS, FakeFactory())
    lib = library_matrices(cfg, ITEMS)
    digest = keys_hash(lib.title_abstract_shas, lib.title_only_shas)
    ours, other = f"cold-2026-12-05-{digest}", "cold-2026-12-01-ffffffff"
    conn = open_store(store_path(cfg.data_dir))
    _insert(conn, Bar(ours, 0.5, 0.4, 1, 3, datetime(2026, 12, 5, tzinfo=timezone.utc).isoformat()))
    _insert(conn, Bar(other, 0.6, 0.45, 1, 3, datetime(2026, 12, other_day, tzinfo=timezone.utc).isoformat()))
    cid = upsert(conn, Candidate("New paper", doi="10.1/n"), "journal", "1", "r", T0)
    conn.executemany("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                     "VALUES (?,?,?,?,?,?)", [(cid, ours, "{}", 0.9, 1, "t"), (cid, other, "{}", 0.1, 0, "t")])
    conn.commit()
    return cfg, conn, cid, ours


def test_the_model_heading_is_the_cold_bar_in_use_with_its_counts(tmp_path):
    cfg, conn, _, ours = _bars_for_library(tmp_path)
    conn.close()
    lines = command.status_lines(cfg, ITEMS)
    model = next(i for i, ln in enumerate(lines) if ln.startswith("Cold model "))
    assert lines[model] == f"Cold model {ours} (in use): bar title and abstract 0.5000, title only 0.4000"
    assert lines[model + 1] == "  candidates scored 1, above the bar 1, unscored 0"


def test_a_cold_bar_for_other_library_vectors_says_so(tmp_path):
    cfg, conn, _, _ = _bars_for_library(tmp_path, other_day=10)
    conn.close()
    lines = command.status_lines(cfg, ITEMS)
    model = next(i for i, ln in enumerate(lines) if ln.startswith("Cold model "))
    assert lines[model].startswith("Cold model cold-2026-12-01-ffffffff (in use): bar title and abstract 0.6000")
    assert lines[model + 1] == ("  computed for an earlier set of library vectors: the next run or `discovery score` "
                                "computes the bar for the current set")
    assert lines[model + 2] == "  candidates scored 1, above the bar 0, unscored 0"


def test_the_model_heading_names_a_learned_bar_in_use(tmp_path):
    from zotwise.discovery.bars import Bar, insert_learned
    cfg, conn, cid, ours = _bars_for_library(tmp_path)
    insert_learned(conn, "fit-1", 0.7, Bar(ours, 0.5, 0.4, 1, 3, "t"), T0)
    conn.execute("INSERT INTO fits (fit_id, kind, base_version, fitted_at, model_kind, active_from, pos_weight, "
                 "neg_weight, qualifies) VALUES ('fit-1', 'run', ?, ?, ?, ?, 5, 20, 1)",
                 (ours, T0.isoformat(), cfg.discovery_learned_model, T0.isoformat()))
    conn.execute("INSERT INTO scores (cand_id, model_version, features, score, above_bar, scored_at) "
                 "VALUES (?, 'fit-1', '{}', 0.2, 0, 't')", (cid,))
    conn.commit()
    conn.close()
    lines = command.status_lines(cfg, ITEMS)
    model = next(i for i, ln in enumerate(lines) if ln.startswith("Learned model "))
    assert lines[model] == f"Learned model fit-1 (in use, on the cold model {ours}): bar 0.7000"
    assert lines[model + 1] == "  candidates scored 1, above the bar 0, unscored 0"
    assert not any(ln.startswith("Cold model ") for ln in lines)


def test_status_without_a_model_revision(tmp_path, monkeypatch):
    # A model with no revision cannot be read from the cache either; the line names both keys.
    cfg = dataclasses.replace(_cfg(tmp_path), embedding_revision=None)
    assert "Vectors cached: none (embedding_model or embedding_revision not set)" in _run(cfg, monkeypatch)


def test_the_run_budget_line_reads_like_the_status_one(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    from zotwise.discovery.budget_file import save
    from zotwise.net.hosts import Budget
    cfg = dataclasses.replace(_cfg(tmp_path), openalex_api_key="KEY")
    live = Budget()
    monkeypatch.setattr("zotwise.discovery.budget_file.host", lambda name: type("H", (), {"budget": live})())
    # No call in this process yet: the reading the last run saved today, not "unknown".
    save(cfg.data_dir, Budget(limit=10000.0, remaining=9881.0), datetime.now(timezone.utc))
    assert command.budget_line(cfg).startswith("OpenAlex budget left today: 9,881 of 10,000 (as of ")
    live.limit, live.remaining = 100000.0, 99000.0
    assert command.budget_line(cfg) == "OpenAlex budget left today: 99,000 of 100,000"


def test_status_gives_the_labels_by_kind(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    conn = open_store(store_path(cfg.data_dir))
    ids = [upsert(conn, Candidate(f"Paper {i}", doi=f"10.1/{i}", authors=({"family": "Lee"},)), "journal", "1", "r",
                  T0) for i in range(4)]
    conn.executemany("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?,?,1,?,'t')",
                     [(ids[0], "pos", "zotero_save"), (ids[1], "pos", "zotero_save"), (ids[2], "pos", "tick"),
                      (ids[3], "neg", "unsaved")])
    conn.commit()
    conn.close()
    lines = _run(cfg, monkeypatch).splitlines()
    assert "Labels: neg unsaved 1, pos tick 1, pos zotero_save 2" in lines


def test_status_works_out_the_cut_set_once(tmp_path, monkeypatch):
    # The cut set reads the whole store; on a large store it was the screen's main cost when every line (the queue,
    # the cut lines, explore-only, backlog) worked it out again. One snapshot, one computation.
    # Every module that imports `excluded` by name is counted, the explore runs' "still to triage" too.
    from zotwise.discovery import cuts, queue, status
    from zotwise.discovery.explore import triage as explore_triage
    cfg = dataclasses.replace(_rich_store(tmp_path), discovery_cuts=("retracted",))
    calls = []
    real = cuts.excluded

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)
    for mod in (queue, status, explore_triage):
        monkeypatch.setattr(mod, "excluded", counting)
    lines = command.status_lines(cfg, [])
    assert any(x.startswith("Explore runs waiting for triage:") for x in lines), lines
    assert len(calls) == 1, lines
    assert any(x.startswith("Due for weekly triage:") for x in lines)


def test_the_control_status_works_out_the_cut_set_once_too(tmp_path, monkeypatch):
    # The app polls the control status: its discovery section and its explore runs share one cut set.
    from zotwise.control import status as control_status
    from zotwise.discovery import cuts, queue, status
    from zotwise.discovery.explore import triage as explore_triage
    cfg = dataclasses.replace(_rich_store(tmp_path), discovery_cuts=("retracted",))
    calls = []
    real = cuts.excluded

    def counting(*args, **kwargs):
        calls.append(1)
        return real(*args, **kwargs)
    for mod in (queue, status, explore_triage):
        monkeypatch.setattr(mod, "excluded", counting)
    got = control_status.discovery(cfg)
    assert got["explore_runs"], got
    assert len(calls) == 1, got
