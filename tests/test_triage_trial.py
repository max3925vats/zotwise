"""The triage trial: the stratified named sample and its reuse, runs per configuration
on either route, the trial note, and `--score` on ticked boxes. And the triage step of a real `discovery run`."""

import argparse
import io
import json
import re
from datetime import date

import pytest

from zotwise.discovery.store import open_store, store_path
from zotwise.discovery.triage import sample as smp
from zotwise.discovery.triage.command import trial_command
from zotwise.discovery.triage.trial import DEFAULT_CONFIGS, parse_configs
from zotwise.discovery.triage.trial_note import BOX, read_ticks

from triage_fakes import FakeClient, FakeTriage, add_candidates, give_options, make_config, skill, verdict_line, \
    write_hubs

DAY = date(2026, 11, 23)


def test_sample_is_200_in_ten_bands_with_title_only_in_their_share():
    pop = [(i, i / 1000, i % 5 == 0) for i in range(1000)]        # a fifth title only
    got = smp.draw(pop)
    assert len(got) == 200 and len({m.cand_id for m in got}) == 200
    for b in range(1, 11):
        band = [m for m in got if m.band == b]
        assert len(band) == 20 and sum(m.title_only for m in band) == 4
    band_of = {m.cand_id: m.band for m in got}
    assert all((band_of[c] - 1) * 100 <= c < band_of[c] * 100 for c in band_of)     # bands by score
    assert smp.draw(pop) == got                                     # fixed seed
    assert [m.position for m in got] == list(range(200))
    assert len({m.band for m in got[:20]}) > 3                      # the stored order mixes the bands


def test_small_population_is_taken_whole():
    got = smp.draw([(i, i, False) for i in range(37)])
    assert sorted(m.cand_id for m in got) == list(range(37))


# The first default configurations; the tests of the trial machinery name them, since the defaults moved on.
THREE = "claude-sonnet-5-5:medium,claude-sonnet-5-5:high,claude-opus-5-5:medium"


def test_configs():
    # The default trial configurations: the main model and its refusal fallback.
    assert DEFAULT_CONFIGS == ("claude-opus-5:medium", "claude-sonnet-5-5:medium")
    assert parse_configs(None) == [("claude-opus-5", "medium"), ("claude-sonnet-5-5", "medium")]
    assert parse_configs("claude-opus-5-5:high, claude-haiku-5-5:low") == [("claude-opus-5-5", "high"),
                                                                          ("claude-haiku-5-5", "low")]
    with pytest.raises(ValueError):
        parse_configs("claude-opus-5-5:turbo")


@pytest.fixture
def env(tmp_path, monkeypatch):
    give_options(monkeypatch)
    cfg = make_config(tmp_path)
    write_hubs(cfg)
    ids = add_candidates(cfg, 30)
    return cfg, skill(tmp_path), ids


def _trial(cfg, skill_dir, *argv, extractor=None, client=None):
    p = argparse.ArgumentParser()
    p.add_argument("--configs")
    p.add_argument("--route")
    p.add_argument("--limit", type=int)
    p.add_argument("--sample", default="main")
    p.add_argument("--score", action="store_true")
    p.add_argument("--batch", type=int, default=25)
    args = p.parse_args(list(argv))
    args.run_id = "trial1"
    out = io.StringIO()
    code = trial_command(cfg, [], args, out, extractor or FakeTriage(), (lambda: client) if client else None,
                         skill_dir, today=DAY)
    return code, out.getvalue()


def _by_model(verdicts):
    """A session writer whose verdict depends on the model in its argv: set per call below."""
    def write(recs):
        return "".join(verdict_line(r, verdicts(r)) + "\n" for r in recs)
    return write


class PerModel(FakeTriage):
    """Opus says `not` on even cand_ids; Sonnet says read throughout."""

    def __call__(self, argv, cwd, log_path):
        self.model = argv[argv.index("--model") + 1]
        opus = self.model == "claude-opus-5-5"
        self.write = _by_model(lambda r: "not" if opus and r["cand_id"] % 2 == 0 else "read")
        return super().__call__(argv, cwd, log_path)


def test_trial_runs_each_configuration_and_writes_the_note(env):
    cfg, skill_dir, ids = env
    fake = PerModel()
    code, text = _trial(cfg, skill_dir, "--configs", THREE, extractor=fake)
    assert code == 0, text
    assert len(fake.calls) == 6                                     # 30 candidates, 2 sessions, 3 configurations
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT COUNT(*) FROM trial_verdicts").fetchone()[0] == 90
    assert conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0] == 0          # never triage rows
    assert conn.execute("SELECT COUNT(*) FROM labels").fetchone()[0] == 0          # never labels
    note = cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md"
    body = note.read_text()
    assert body.startswith("---\ntype: triage-trial\nsample: \"main\"\n")
    for heading in ("## Verdicts per configuration", "## Agreement between configurations", "## Cost",
                    "## Disagreements"):
        assert heading in body
    assert "| claude-sonnet-5-5:medium (subscription, skill 0.3.0) | no | " in body
    assert "| claude-opus-5-5:medium (subscription, skill 0.3.0) | claude-sonnet-5-5:medium (subscription, skill 0.3.0) | 30 | 15 (50%) | " \
           "15 (50%) |" in body
    assert "| claude-sonnet-5-5:high (subscription, skill 0.3.0) | claude-sonnet-5-5:medium (subscription, skill 0.3.0) | 30 | 30 (100%) |" in body
    tick_lines = [line for line in body.splitlines() if "<!-- cand_id:" in line]
    # One task line per verdict of paper-triage 0.3.0 (read, not), one box each, every line carrying the comment.
    assert len(tick_lines) == 30 and all(len(BOX.findall(line)) == 1 and line.startswith("- [ ] ")
                                         for line in tick_lines)
    assert [line.split()[3] for line in tick_lines[:2]] == ["read", "not"]
    assert "| Configuration | Title only | read | not | could not triage |" in body
    assert "  - claude-opus-5-5:medium (subscription, skill 0.3.0): not. HIC resin" in body
    # A second run reuses the sample, sends nothing already judged, and writes a second note.
    fake2 = PerModel()
    code, text = _trial(cfg, skill_dir, "--configs", THREE, extractor=fake2)
    assert code == 0 and fake2.calls == [] and "(stored)" in text
    assert (note.parent / "Triage trial 2026-11-23 2.md").exists()


def test_score_reads_the_ticks_by_cand_id(env, verbose):
    cfg, skill_dir, ids = env
    _trial(cfg, skill_dir, "--configs", THREE, extractor=PerModel())
    note = cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md"
    lines = note.read_text().splitlines()
    papers = []
    for i, line in enumerate(lines):
        m = re.search(r"cand_id: (\d+)", line)
        if not m:
            continue
        if m.group(1) not in papers:
            papers.append(m.group(1))
        call = "not" if papers.index(m.group(1)) < 4 else "read"      # four agree with Opus, the rest with Sonnet
        lines[i] = line.replace(f"- [ ] {call} ", f"- [x] {call} ")
    note.write_text("\n".join(lines) + "\n")
    code, text = _trial(cfg, skill_dir, "--score")
    assert code == 0, text
    assert "Calls ticked: 15" in text
    assert "| claude-opus-5-5:medium (subscription, skill 0.3.0) | 15 | 4 (27%) | 4 (27%) |" in text
    assert "| claude-sonnet-5-5:medium (subscription, skill 0.3.0) | 15 | 11 (73%) | 11 (73%) |" in text
    assert "Cost" in text and "| Configuration | Candidates |" in text


def test_ticks_more_than_one_box_are_not_counted():
    text = "- [x] close · [x] adjacent · [ ] not <!-- cand_id: 7 -->\n- [ ] close · [ ] adjacent · [X] not " \
           "<!-- cand_id: 8 -->\n- [ ] close · [ ] adjacent · [ ] not <!-- cand_id: 9 -->\n"
    assert read_ticks(text) == ({8: "not"}, [7])


def test_priced_check_on_the_batch_api_takes_the_first_n(env):
    cfg, skill_dir, ids = env
    client = FakeClient(polls_before_end=0)
    code, text = _trial(cfg, skill_dir, "--route", "batch_api", "--limit", "10", "--configs",
                        "claude-sonnet-5-5:medium", client=client)
    assert code == 0, text
    (bid, requests), = client.created
    conn = open_store(store_path(cfg.data_dir))
    first = [r[0] for r in conn.execute("SELECT cand_id FROM trial_samples WHERE name = 'main' ORDER BY position "
                                        "LIMIT 10")]
    assert sorted(int(r["custom_id"][1:]) for r in requests) == sorted(first)
    assert "Batch API estimate (claude-sonnet-5-5, batch prices)" in text
    body = (cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md").read_text()
    assert "| claude-sonnet-5-5:medium (batch_api, skill 0.3.0) | 10 | 1 | 10 | 10 (100%) | 95% | 42000 | 1500 |" in body


def test_title_only_split_in_the_trial_note(env):
    cfg, skill_dir, ids = env
    _trial(cfg, skill_dir, "--configs", "claude-sonnet-5-5:medium", extractor=FakeTriage())
    body = (cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md").read_text()
    assert "| claude-sonnet-5-5:medium (subscription, skill 0.3.0) | no | 23 | 0 | 0 |" in body
    assert "| claude-sonnet-5-5:medium (subscription, skill 0.3.0) | yes | 7 | 0 | 0 |" in body
    assert "title only" in body and "above the bar" in body


# The triage step of a real `discovery run`

def test_real_run_records_kind_run_then_triages(tmp_path, monkeypatch):
    import test_discovery_score_command as sc
    from zotwise.discovery import command
    from zotwise.net import reset_hosts
    from discovery_fakes import FakeWeb
    from related_fakes import FakeFactory
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    try:
        web = FakeWeb({"api.crossref.org": sc._crossref, "api.openalex.org": sc._openalex},
                      headers={"api.openalex.org": sc.BUDGET})
        cfg = sc._setup(tmp_path, monkeypatch, web)
        write_hubs(cfg)
        from zotwise.discovery import sunday
        library = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
        monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: library)
        # The default triage_model, under the pinned skill (read or not).
        fake = FakeTriage(model="claude-opus-5", write=lambda recs: "".join(verdict_line(r, "read") + "\n"
                                                                            for r in recs))
        out = io.StringIO()
        code = command.discovery_main(["run", "--feeds", "journal"], out, FakeFactory(), fake)
    finally:
        reset_hosts()
    text = out.getvalue()
    assert "triage and the note follow" in text and "Triage:" in text and "Labels:" in text, text
    # The feeds stage's line names only the feeds; the run's outcome in parts is its last line, after the note.
    assert "Feeds: ok" in text and "Outcome: ok" not in text, text
    lines = [line for line in text.splitlines() if not line.startswith("Log: ")]
    # The store upkeep follows the note; the outcome stays the last line.
    assert lines[-3].startswith("Note: ") and lines[-2].startswith("Tidy: ")
    assert lines[-1].startswith("Outcome: feeds ok · triage done (1 triaged) · note "), lines[-1]
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT kind FROM runs").fetchone()[0] == "run"
    tri = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["triage"]
    assert tri["triaged"] == 1 and tri["due_after"] == 0
    triaged = conn.execute("SELECT COUNT(*) FROM triage").fetchone()[0]
    assert code == 0 and triaged == 1 and fake.batches[0][0]["title"]
    notes = list(cfg.vault_root.rglob("*Discovery*.md"))                          # the Sunday note
    assert len(notes) == 1 and "type: discovery" in notes[0].read_text()
    assert json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["note"]["name"] == notes[0].stem
    assert json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["model_version"]


def test_a_run_by_hand_at_a_cap_stops_with_exit_3_and_no_note(tmp_path, monkeypatch, capsys):
    # Only the scheduled run waits at a cap; by hand the fetched papers are stored, the window moves, and the run
    # says to triage and write the note later.
    import test_discovery_score_command as sc
    from test_sunday_usage import usage_log
    from zotwise.discovery import command
    from zotwise.net import reset_hosts
    from discovery_fakes import FakeWeb
    from related_fakes import FakeFactory
    reset_hosts(clock=lambda: 0.0, sleep=lambda s: None)
    try:
        web = FakeWeb({"api.crossref.org": sc._crossref, "api.openalex.org": sc._openalex},
                      headers={"api.openalex.org": sc.BUDGET})
        cfg = sc._setup(tmp_path, monkeypatch, web)
        write_hubs(cfg)
        usage_log(cfg.data_dir, 0.2, 0.95)                    # over the weekly cap
        from zotwise.discovery import sunday
        library = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())["items"]
        monkeypatch.setattr(sunday, "refresh_inventory", lambda c, fetch=None: library)
        fake = FakeTriage(model="claude-opus-5")
        out = io.StringIO()
        code = command.discovery_main(["run", "--feeds", "journal"], out, FakeFactory(), fake)
    finally:
        reset_hosts()
    text = out.getvalue()
    assert code == 3 and fake.calls == [], text
    assert not list(cfg.vault_root.rglob("*Discovery*.md"))
    lines = [line for line in text.splitlines() if not line.startswith("Log: ")]     # the log path comes after
    # The stop is an error, so it is the last line on stderr; the outcome is stdout's last line.
    stop, last = capsys.readouterr().err.splitlines()[-1], lines[-1]
    assert "zotwise discovery triage" in stop and "zotwise discovery note" in stop and "no note written" in stop
    # The last line gives the run's outcome in parts: feeds ok never reads as the whole run done.
    assert last.startswith("Outcome: feeds ok · triage stopped at 0 of ") and last.endswith(" · no note"), last
    conn = open_store(store_path(cfg.data_dir))
    assert conn.execute("SELECT outcome FROM runs").fetchone()[0] == "ok"          # the window moves
    tri = json.loads(conn.execute("SELECT counts FROM runs").fetchone()[0])["triage"]
    assert tri["triaged"] == 0 and isinstance(tri["due_after"], int) and tri["due_after"] > 0
    assert conn.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] > 0


FIVE = ("claude-sonnet-5-5:medium,claude-sonnet-5-5:high,claude-opus-5-5:medium,claude-opus-5:medium,"
        "claude-opus-5:high")


class ServesAsked(FakeTriage):
    """Each session is served by the model its argv asks for, so every configuration's sessions pass the check."""

    def __call__(self, argv, cwd, log_path):
        self.model = argv[argv.index("--model") + 1]
        return super().__call__(argv, cwd, log_path)


def _cost_table(body):
    section = body.split("## Cost", 1)[1].split("## Disagreements", 1)[0]
    return [line for line in section.splitlines() if line.startswith("| claude-")]


def test_five_configurations_two_of_them_opus_5_are_all_priced(env):
    cfg, skill_dir, _ = env
    big = {"input_tokens": 100_000, "cache_creation_input_tokens": 10_000, "cache_read_input_tokens": 100_000,
           "output_tokens": 50_000}
    code, text = _trial(cfg, skill_dir, "--configs", FIVE, extractor=ServesAsked(usage=big))
    assert code == 0, text
    body = (cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23.md").read_text()
    rows = _cost_table(body)
    assert len(rows) == 5
    assert sum(row.startswith("| claude-opus-5:") for row in rows) == 2
    assert "no price" not in body
    assert all("$0.00" not in row for row in rows)                  # tokens were used, so every row costs something


def test_all_judged_trial_runs_no_session_and_rewrites_the_note(env):
    cfg, skill_dir, _ = env
    code, _ = _trial(cfg, skill_dir, "--configs", FIVE, extractor=ServesAsked())
    assert code == 0
    again = ServesAsked()
    code, text = _trial(cfg, skill_dir, "--configs", FIVE, extractor=again)
    assert code == 0, text
    assert again.calls == []                                         # no session
    assert text.count("30 of 30 already judged, 0 to go") == 5
    second = cfg.vault_root / cfg.discovery_dir / "Triage trial 2026-11-23 2.md"
    rows = _cost_table(second.read_text())
    assert len(rows) == 5 and "no price" not in second.read_text()


def test_a_trial_arm_checks_the_triage_caps_before_each_session(env):
    from zotwise import sessions
    from test_usage_caps_runs import usage_log
    cfg, skill_dir, ids = env
    usage_log(cfg.data_dir, 0.95, 0.2)                          # over the 5-hour cap
    sessions.configure(sessions.settings_for(cfg, "triage"))
    fake = PerModel()
    code, text = _trial(cfg, skill_dir, "--configs", THREE, extractor=fake)
    assert code == 3 and fake.calls == [], text
    assert "5-hour" in text


@pytest.mark.parametrize("argv", [("--limit", "0"), ("--limit", "-2"), ("--batch", "0")])
def test_a_trial_limit_or_batch_below_one_is_refused_before_any_session(env, argv):
    cfg, skill_dir, ids = env
    fake = PerModel()
    code, text = _trial(cfg, skill_dir, "--configs", THREE, *argv, extractor=fake)
    assert code == 2 and "--batch and --limit must be at least 1" in text
    assert fake.calls == []


def test_the_short_score_table_sorts_on_the_percentage_not_the_text():
    from zotwise.discovery.triage.command import best_first
    rows = ["| A | 10 | 9 (90%) | x |", "| B | 100 | 10 (10%) | x |", "| C | 0 | - | x |", "| D | 20 | 19 (95%) | x |"]
    assert [r.split("|")[1].strip() for r in best_first(rows)] == ["D", "A", "B", "C"]


@pytest.mark.parametrize("other", ["score", "ticked", "from_ticks", "score_ticks"])
def test_variant_with_score_or_ticked_is_refused(env, other):
    cfg, skill_dir, ids = env
    p = argparse.Namespace(configs=None, route=None, limit=None, sample="main", score=other == "score",
                           ticked=other == "ticked", from_ticks=other == "from_ticks",
                           score_ticks=other == "score_ticks", batch=25, variant="b", run_id="trial1")
    out = io.StringIO()
    import contextlib
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = trial_command(cfg, [], p, out, PerModel(), None, skill_dir, today=DAY)
    flag = other.replace("_", "-")
    assert code == 2 and f"--variant and --{flag} do not go together" in out.getvalue() + err.getvalue()


def test_a_usd_total_caps_the_trials_batch_api_arm_and_its_line_names_it(env):
    # The lower total matters only where the trial spends: its Batch API arm. Its line names --usd-total, so a
    # regression that handed the arm the config cap would show.
    cfg, skill_dir, ids = env
    client = FakeClient(polls_before_end=0)
    p = argparse.Namespace(configs="claude-sonnet-5-5:medium", route="batch_api", limit=10, sample="main",
                           score=False, batch=25, run_id="trial1", usd_total=0.05)
    out = io.StringIO()
    code = trial_command(cfg, [], p, out, FakeTriage(), lambda: client, skill_dir, today=DAY)
    text = out.getvalue()
    assert code == 0, text
    assert "requests fit within this run's cap, --usd-total ($0.05)" in text, text
    (_, requests), = client.created
    assert 0 < len(requests) < 10, text
