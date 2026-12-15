"""The trial note's one box per line, the reader that gathers a paper's ticks across lines, trial verdicts kept per
skill version, and `triage-trial --ticked`, which reruns only the papers already called by hand and carries
those calls."""

import argparse
import io
import re
import sqlite3
from datetime import date

import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage.command import trial_command
from zotwise.discovery.triage.store import ensure_tables
from zotwise.discovery.triage.trial_note import read_ticks

from triage_fakes import FakeTriage, add_candidates, give_options, make_config, skill, verdict_line, write_hubs

DAY = date(2026, 11, 23)
LATER = date(2026, 11, 24)


@pytest.fixture
def env(tmp_path, monkeypatch):
    give_options(monkeypatch)
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    ids = add_candidates(cfg, 30)
    return cfg, skill(tmp_path), ids


def _trial(cfg, skill_dir, *argv, extractor=None, today=DAY):
    p = argparse.ArgumentParser()
    for flag in ("--configs", "--route"):
        p.add_argument(flag)
    p.add_argument("--limit", type=int)
    p.add_argument("--sample", default="main")
    p.add_argument("--score", action="store_true")
    p.add_argument("--ticked", action="store_true")
    p.add_argument("--batch", type=int, default=25)
    args = p.parse_args(list(argv))
    args.run_id = f"trial-{today.isoformat()}"
    out = io.StringIO()
    code = trial_command(cfg, [], args, out, extractor or FakeTriage(), None, skill_dir, today=today)
    return code, out.getvalue()


class Rule(FakeTriage):
    """Each session is served by the model it asks for; `rule(model, cand_id)` gives the verdict."""

    def __init__(self, rule):
        super().__init__()
        self.rule = rule

    def __call__(self, argv, cwd, log_path):
        self.model = argv[argv.index("--model") + 1]
        model = self.model
        self.write = lambda recs: "".join(verdict_line(r, self.rule(model, r["cand_id"])) + "\n" for r in recs)
        return super().__call__(argv, cwd, log_path)


def opus_not_on_even(model, cid):
    return "not" if model == "claude-opus-5-5" and cid % 2 == 0 else "read"


def opus_not_on_fourth(model, cid):
    return "not" if model == "claude-opus-5-5" and cid % 4 == 0 else "read"


TWO = "claude-opus-5-5:medium,claude-sonnet-5-5:medium"


def _note(cfg, name="Triage trial 2026-11-23.md"):
    return cfg.vault_root / cfg.discovery_dir / name


def _tick(path, calls):
    """Ticks `calls` (cand_id -> verdict) the way Obsidian does: the box on that verdict's own line."""
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        m = re.search(r"<!-- cand_id: (\d+) -->", line)
        if m and int(m.group(1)) in calls and line.startswith(f"- [ ] {calls[int(m.group(1))]} "):
            lines[i] = line.replace("- [ ] ", "- [x] ", 1) + " ✅ 2026-11-23"
    path.write_text("\n".join(lines) + "\n")


# The reader

def test_one_tick_across_three_lines_is_a_call():
    text = "- [ ] close <!-- cand_id: 7 -->\n- [x] adjacent <!-- cand_id: 7 -->\n- [ ] not <!-- cand_id: 7 -->\n"
    assert read_ticks(text) == ({7: "adjacent"}, [])


def test_two_ticks_across_lines_is_a_double_tick_and_none_is_no_call():
    text = ("- [x] close <!-- cand_id: 7 -->\n- [ ] adjacent <!-- cand_id: 7 -->\n- [X] not <!-- cand_id: 7 -->\n"
            "- [ ] close <!-- cand_id: 8 -->\n- [ ] adjacent <!-- cand_id: 8 -->\n- [ ] not <!-- cand_id: 8 -->\n")
    assert read_ticks(text) == ({}, [7])


def test_text_after_the_comment_is_ignored():
    text = "- [x] not <!-- cand_id: 9 --> ✅ 2026-11-22\n- [ ] close <!-- cand_id: 9 --> [x] adjacent\n"
    assert read_ticks(text) == ({9: "not"}, [])


def test_the_old_one_line_form_is_still_read():
    text = ("- [x] close · [x] adjacent · [ ] not <!-- cand_id: 7 -->\n"
            "- [ ] close · [ ] adjacent · [X] not <!-- cand_id: 8 -->\n"
            "- [ ] close · [ ] adjacent · [ ] not <!-- cand_id: 9 -->\n")
    assert read_ticks(text) == ({8: "not"}, [7])


def test_score_on_three_lines_equals_the_one_line_form(env):
    cfg, skill_dir, ids = env
    _trial(cfg, skill_dir, "--configs", TWO, extractor=Rule(opus_not_on_even))
    path = _note(cfg)
    dis = sorted({int(c) for c in re.findall(r"cand_id: (\d+)", path.read_text())})
    calls = {c: ("not" if i < 4 else "read") for i, c in enumerate(dis)}
    _tick(path, calls)
    code, three = _trial(cfg, skill_dir, "--score")
    assert code == 0 and f"Calls ticked: {len(dis)}" in three
    one = "\n".join(f"- [{'x' if calls[c] == 'read' else ' '}] read · "
                    f"[{'x' if calls[c] == 'not' else ' '}] not <!-- cand_id: {c} -->" for c in dis)
    path.write_text(path.read_text().split("## Disagreements")[0] + "## Disagreements\n\n" + one + "\n")
    code, old = _trial(cfg, skill_dir, "--score")
    assert code == 0 and old == three


# Skill versions

OLD_TABLES = """
CREATE TABLE triage (cand_id INTEGER, prompt_hash TEXT, verdict TEXT, reason TEXT, hubs TEXT, model TEXT, mode TEXT,
    batch_id TEXT, time TEXT);
CREATE TABLE trial_verdicts (sample TEXT, model TEXT, effort TEXT, route TEXT, cand_id INTEGER, verdict TEXT,
    reason TEXT, hubs TEXT, batch_id TEXT, time TEXT, PRIMARY KEY (sample, model, effort, route, cand_id));
CREATE TABLE trial_usage (sample TEXT, model TEXT, effort TEXT, route TEXT, run_id TEXT, sessions INTEGER,
    candidates INTEGER, input_tokens INTEGER, cache_creation_input_tokens INTEGER, cache_read_input_tokens INTEGER,
    output_tokens INTEGER, seconds REAL, PRIMARY KEY (sample, model, effort, route, run_id));
INSERT INTO trial_verdicts VALUES ('main', 'm', 'medium', 'subscription', 5, 'close', 'r', '[]', 'b', 't');
INSERT INTO trial_usage VALUES ('main', 'm', 'medium', 'subscription', 'run1', 1, 1, 10, 0, 0, 5, 1.0);
"""


def test_rows_from_before_skill_versions_become_0_1_1(tmp_path):
    conn = sqlite3.connect(tmp_path / "store.sqlite")
    conn.executescript(OLD_TABLES)
    ensure_tables(conn)
    assert conn.execute("SELECT skill_version, verdict FROM trial_verdicts").fetchall() == [("0.1.1", "close")]
    assert conn.execute("SELECT skill_version, sessions, requests FROM trial_usage").fetchall() == [("0.1.1", 1, None)]
    # The version is part of the key now: the same configuration and paper under a new skill is a second row.
    conn.execute("INSERT INTO trial_verdicts (sample, model, effort, route, skill_version, cand_id, verdict) "
                 "VALUES ('main', 'm', 'medium', 'subscription', '0.2.0', 5, 'not')")
    assert conn.execute("SELECT COUNT(*) FROM trial_verdicts").fetchone()[0] == 2
    ensure_tables(conn)                                               # a second open changes nothing
    assert conn.execute("SELECT COUNT(*) FROM trial_verdicts").fetchone()[0] == 2


def _bump(skill_dir, version="0.3.1"):
    path = skill_dir / "SKILL.md"
    path.write_text(re.sub(r"Version \d+\.\d+\.\d+\.", f"Version {version}.", path.read_text()))


def test_a_new_skill_reruns_a_judged_configuration_and_keeps_the_old_rows(env):
    cfg, skill_dir, _ = env
    _trial(cfg, skill_dir, "--configs", "claude-sonnet-5-5:medium", extractor=Rule(opus_not_on_even))
    _bump(skill_dir)
    again = Rule(opus_not_on_even)
    code, text = _trial(cfg, skill_dir, "--configs", "claude-sonnet-5-5:medium", extractor=again, today=LATER)
    assert code == 0, text
    assert len(again.calls) == 2 and "skill 0.3.1: 0 of 30 already judged, 30 to go" in text
    conn = open_store(store_path(cfg.data_dir))
    got = dict(conn.execute("SELECT skill_version, COUNT(*) FROM trial_verdicts GROUP BY skill_version").fetchall())
    assert got == {"0.3.0": 30, "0.3.1": 30}
    body = _note(cfg, "Triage trial 2026-11-24.md").read_text()
    cost = body.split("## Cost")[1]
    assert cost.index("(subscription, skill 0.3.1)") < cost.index("(subscription, skill 0.3.0)")


# --ticked

def test_ticked_reruns_only_called_papers_and_carries_the_calls(env, verbose):
    cfg, skill_dir, _ = env
    _trial(cfg, skill_dir, "--configs", TWO, extractor=Rule(opus_not_on_even))
    first = _note(cfg)
    dis = sorted({int(c) for c in re.findall(r"cand_id: (\d+)", first.read_text())})
    calls = {c: ("not" if c % 4 == 0 else "read") for c in dis[:6]}
    calls[dis[6]] = "both"                                            # not a verdict line: stays unticked
    _tick(first, calls)
    called = {c: v for c, v in calls.items() if v != "both"}
    _bump(skill_dir)
    fake = Rule(opus_not_on_fourth)
    code, text = _trial(cfg, skill_dir, "--ticked", "--configs", TWO, extractor=fake, today=LATER)
    assert code == 0, text
    assert "--ticked: 6 calls read" in text
    assert sorted(r["cand_id"] for batch in fake.batches for r in batch) == sorted(list(called) * 2)
    body = _note(cfg, "Triage trial 2026-11-24.md").read_text()
    still = [c for c in called if c % 4 == 0]                         # Opus and Sonnet still disagree
    agreed = [c for c in called if c % 4 != 0]
    assert still and agreed
    for c in still:
        assert f"- [x] {called[c]} <!-- cand_id: {c} -->" in body
        others = [v for v in ("read", "not") if v != called[c]]
        assert all(f"- [ ] {v} <!-- cand_id: {c} -->" in body for v in others)
    section = body.split("## Your earlier calls, now agreed")[1]
    for c in agreed:
        assert re.search(rf"your call read; the configurations: read\. <!-- agreed cand_id: {c}, call: read -->",
                         section)
    code, scored = _trial(cfg, skill_dir, "--score")
    assert code == 0, scored
    assert "Triage trial 2026-11-24.md" in scored and "Calls ticked: 6" in scored
    # Opus 0.3.1 says `not` on the still-disagreeing ones, as he called them; Sonnet says read on all six.
    assert "| claude-opus-5-5:medium (subscription, skill 0.3.1) | 6 | 6 (100%) |" in scored
    assert f"| claude-sonnet-5-5:medium (subscription, skill 0.3.1) | 6 | {len(agreed)} (" in scored


def test_ticked_without_calls_runs_nothing(env):
    cfg, skill_dir, _ = env
    _trial(cfg, skill_dir, "--configs", TWO, extractor=Rule(opus_not_on_even))
    fake = Rule(opus_not_on_even)
    code, text = _trial(cfg, skill_dir, "--ticked", "--configs", TWO, extractor=fake, today=LATER)
    assert code == 1 and "no calls ticked" in text and fake.calls == []


def test_a_rebuild_stopped_halfway_leaves_the_old_table_whole(tmp_path, monkeypatch):
    # The rebuild renames, recreates, copies and drops; stopped between those steps it must keep nothing of itself.
    from zotwise.discovery.triage import store as triage_store
    conn = sqlite3.connect(tmp_path / "store.sqlite")
    conn.executescript(OLD_TABLES)

    def stop(*args, **kwargs):
        raise KeyboardInterrupt
    monkeypatch.setattr(triage_store, "_add_columns", stop)
    with pytest.raises(KeyboardInterrupt):
        triage_store._key_skill_version(conn, "trial_verdicts")
    names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert "trial_verdicts_before_skill" not in names
    assert conn.execute("SELECT verdict FROM trial_verdicts").fetchall() == [("close",)]
    assert "skill_version" not in {r[1] for r in conn.execute("PRAGMA table_info(trial_verdicts)")}
