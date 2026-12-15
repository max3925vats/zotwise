"""The redesign test's arms: read/not verdicts for paper-triage 0.3.0 and later, the arm column in the trial
tables, the inputs of arms B, C and D, the interests file kept to one version, and `--limit` and `--left`."""

import argparse
import io
import json
import sqlite3

import numpy as np
import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import examples as ex
from zotwise.discovery.triage import tick_sample
from zotwise.discovery.triage.command import trial_command
from zotwise.discovery.triage.examples import Extra, load_examples
from zotwise.discovery.triage.inputs import verdicts_for
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.triage.tick_sample import Stratum, ensure_tick_sample
from zotwise.discovery.triage.validate import check_lines
from zotwise.discovery.ticks import ensure_table as ensure_ticks
from zotwise.related import cache

from triage_fakes import FakeTriage, add_candidates, give_options, make_config, write_hubs

DESIGN = (Stratum("close, read", "close", True, None, None), Stratum("close, not read", "close", False, 3, None))
SAMPLE = "t"


def _skill(tmp_path, version="0.3.0"):
    folder = tmp_path / f"skill-{version}"
    folder.mkdir()
    (folder / "SKILL.md").write_text(f"---\nname: paper-triage\n---\nfake triage skill\n\nVersion {version}.\n")
    return folder


def read_all(records):
    return "".join(json.dumps({"cand_id": r["cand_id"], "verdict": "read" if i % 2 == 0 else "not",
                               "reason": "fits", "hubs": []}) + "\n" for i, r in enumerate(records))


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setitem(tick_sample.DESIGNS, SAMPLE, DESIGN)
    give_options(monkeypatch)
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    ids = add_candidates(cfg, 16)
    conn = open_store(store_path(cfg.data_dir))
    ensure_tables(conn)
    ensure_ticks(conn)
    # Ten ticked papers make the sample's list; six more are ticks outside the sample.
    conn.executemany("INSERT INTO reading_ticks (cand_id, list, read, imported_at) VALUES (?,?,?,'t')",
                     [(c, "close", int(i < 5)) for i, c in enumerate(ids[:10])]
                     + [(c, "other", int(i < 2)) for i, c in enumerate(ids[10:])])
    conn.execute("UPDATE candidates SET doi = NULL WHERE cand_id = ?", (ids[0],))
    conn.commit()
    ensure_tick_sample(conn, SAMPLE, "now")
    conn.close()
    return cfg, ids, _skill(tmp_path)


def _args(**kw):
    base = dict(batch=None, from_ticks=False, sample=SAMPLE, run_id="run1", score=False, configs=None, route=None,
                limit=None, variant="B", left=False, skill_dir=None, ticked=False)
    base.update(kw)
    return argparse.Namespace(**base)


def _rows(cfg, sql, *params):
    conn = sqlite3.connect(store_path(cfg.data_dir))
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def test_two_verdicts_from_0_3_0():
    assert verdicts_for("0.2.1") == ("close", "adjacent", "not") and verdicts_for("0.3.0") == ("read", "not")
    line = json.dumps({"cand_id": 1, "verdict": "read", "reason": "r", "hubs": []})
    assert 1 in check_lines(line, {1}, {}, verdicts=verdicts_for("0.3.0")).verdicts
    old = check_lines(line, {1}, {})
    assert not old.verdicts and "is not close, adjacent or not" in old.dropped[0]
    close = json.dumps({"cand_id": 1, "verdict": "close", "reason": "r", "hubs": []})
    assert "is not read or not" in check_lines(close, {1}, {}, verdicts=("read", "not")).dropped[0]


def test_trial_tables_gain_the_arm_column(tmp_path):
    conn = sqlite3.connect(tmp_path / "s.sqlite")
    conn.execute("CREATE TABLE trial_verdicts (sample TEXT, model TEXT, effort TEXT, route TEXT, skill_version TEXT, "
                 "cand_id INTEGER, verdict TEXT, reason TEXT, hubs TEXT, batch_id TEXT, time TEXT, "
                 "PRIMARY KEY (sample, model, effort, route, skill_version, cand_id))")
    conn.execute("INSERT INTO trial_verdicts VALUES ('main','m','e','subscription','0.2.1',1,'close','r','[]','b','t')")
    conn.execute("CREATE TABLE triage (cand_id INTEGER, prompt_hash TEXT, verdict TEXT, reason TEXT, hubs TEXT, "
                 "model TEXT, mode TEXT, batch_id TEXT, time TEXT)")
    conn.execute("CREATE TABLE triage_batches (batch_id TEXT PRIMARY KEY)")
    ensure_tables(conn)
    assert conn.execute("SELECT variant, verdict FROM trial_verdicts").fetchall() == [("", "close")]
    pk = [r[1] for r in conn.execute("PRAGMA table_info(trial_verdicts)") if r[5]]
    assert "variant" in pk


def test_arm_b_runs_today_inputs_and_keeps_its_verdicts_apart(env):
    cfg, ids, skill = env
    fake = FakeTriage(write=read_all)
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=skill), out, fake) == 0
    rows = _rows(cfg, "SELECT variant, skill_version, model, COUNT(*) FROM trial_verdicts GROUP BY 1, 2, 3")
    assert rows == [("B", "0.3.0", cfg.triage_model, 8)]
    sent = [r for batch in fake.batches for r in batch]
    assert all("hub_options" in r for r in sent) and fake.hubs_seen[0]
    in_sample = bool(_rows(cfg, "SELECT 1 FROM trial_samples WHERE cand_id = ?", ids[0]))
    assert [r.get("no_identifier") for r in sent if r["cand_id"] == ids[0]] == ([True] if in_sample else [])
    assert all("no_identifier" not in r for r in sent if r["cand_id"] != ids[0])
    text = out.getvalue()
    result = json.loads(text.split("trial-triage-result: ")[1].splitlines()[0])
    assert result == {"exit_reason": "done", "queue_left": 0, "triaged": 8, "usd_spent": 0, "window_status": ""}


def test_limit_counts_what_is_left_and_left_says_so(env):
    cfg, _, skill = env
    out = io.StringIO()
    trial_command(cfg, [], _args(skill_dir=skill, limit=4), out, FakeTriage(write=read_all))
    assert '"exit_reason": "limit"' in out.getvalue() and '"queue_left": 4' in out.getvalue()
    trial_command(cfg, [], _args(skill_dir=skill, limit=4, run_id="run2"), io.StringIO(), FakeTriage(write=read_all))
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=skill, left=True), out) == 0
    assert out.getvalue().strip().endswith("8 of 8 judged, 0 left")


def test_an_arm_refuses_an_old_skill(env, tmp_path):
    cfg, _, _ = env
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=_skill(tmp_path, "0.2.1")), out, FakeTriage()) == 1
    assert "need paper-triage 0.3.0 or later" in out.getvalue()


def test_arm_d_sends_interests_and_no_hubs(env, tmp_path):
    cfg, _, skill = env
    interests = tmp_path / "interests_v1.md"
    interests.write_text("# Research interests\n\nI read chromatography.\n")
    cfg = make_config(tmp_path, triage_interests_file=interests)
    fake = FakeTriage(write=read_all)
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=skill, variant="D"), out, fake) == 0
    assert fake.hubs_seen == [None] and fake.interests_seen[0].startswith("# Research interests")
    assert all("hub_options" not in r for r in fake.batches[0])
    usage = _rows(cfg, "SELECT DISTINCT interests_file, interests_sha256 FROM trial_usage WHERE variant = 'D'")
    assert usage[0][0] == "interests_v1.md" and len(usage[0][1]) == 64
    # A different file content for the same arm is refused, before any session.
    interests.write_text("# Research interests\n\nEdited.\n")
    out = io.StringIO()
    fake = FakeTriage(write=read_all)
    assert trial_command(cfg, [], _args(skill_dir=skill, variant="D", run_id="run2"), out, fake) == 1
    assert "one version of the interests file" in out.getvalue() and not fake.calls


def test_arm_d_stops_without_an_interests_file(env):
    cfg, _, skill = env
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=skill, variant="D"), out, FakeTriage()) == 1
    assert "triage_interests_file" in out.getvalue()


def test_ticks_join_the_examples_and_the_sample_never_does(env, monkeypatch):
    cfg, ids, _ = env
    monkeypatch.setattr(ex, "cached_vectors", lambda cfg, texts: {cache.profile_sha(t): np.ones(4) for t in texts})
    conn = open_store(store_path(cfg.data_dir))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'pos', 1, 'zotero_save', 't')",
                 (ids[11],))
    conn.execute("INSERT INTO labels (cand_id, label, weight, source, time) VALUES (?, 'neg', 1, 'unsaved', 't')",
                 (ids[1],))
    conn.commit()
    bar = type("B", (), {"mean_title_abstract": None, "mean_title_only": None})()
    sample = {ids[1]}
    got = load_examples(cfg, conn, [], bar, extra=Extra(frozenset({ids[10], ids[11]}),
                                                         frozenset({ids[12], ids[13]}), frozenset(sample)))
    saved = {r["title"] for r in got.saved.shown}
    passed = {r["title"] for r in got.passed.shown}
    assert saved == {"Paper 10 on chromatography", "Paper 11 on chromatography"}
    assert passed == {"Paper 12 on chromatography", "Paper 13 on chromatography"}    # the sample's label left out
    conn.close()


def test_arm_d_stops_when_the_file_changes_partway(env, tmp_path):
    cfg, _, skill = env
    interests = tmp_path / "interests_v1.md"
    interests.write_text("v1\n")
    cfg = make_config(tmp_path, triage_interests_file=interests)

    def edit_then_answer(records):
        interests.write_text("edited\n")
        return read_all(records)
    fake = FakeTriage(write=edit_then_answer)
    out = io.StringIO()
    assert trial_command(cfg, [], _args(skill_dir=skill, variant="D", batch=2), out, fake) == 1
    assert len(fake.calls) == 1 and "changed during the run" in out.getvalue()
    assert '"exit_reason": "stopped"' in out.getvalue()


def test_left_through_the_command_keeps_no_run_log(env, monkeypatch):
    # `--left` reads only (the unattended script's check calls it), so it writes no log under data/logs.
    from zotwise.discovery import command
    cfg, _, skill = env
    cfg.zotero_out_dir.mkdir(parents=True, exist_ok=True)
    (cfg.zotero_out_dir / "inventory.json").write_text('{"items": []}')
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    code = command.discovery_main(["triage-trial", "--variant", "B", "--left", "--sample", SAMPLE,
                                   "--skill-dir", str(skill)], out)
    assert code == 0 and "0 of 8 judged, 8 left" in out.getvalue()
    assert not (cfg.data_dir / "logs" / "runs").exists() and "Log: " not in out.getvalue()
