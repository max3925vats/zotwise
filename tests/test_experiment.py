"""`zotwise experiment run` and `report`, with the fake Zotero API, the fake session and
the fake embedder. No test runs claude or loads a model."""

import io
import json
import os
import shutil
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.experiment import report as report_mod
from zotwise.experiment.plan import skill_hash
from zotwise.experiment.report import run_report
from zotwise.experiment.run import RunOptions, run_experiment
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.skill import SKILL_DIR
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
from zotwise.refs.run import Clients
from zotwise.session_tmp import session_tmp

from ingest_fakes import CURRENT, FIXTURE_060, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from related_fakes import fake_loader

ARM = "claude-opus-5-5_high"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    """A library of four papers, extracted and rendered by ingest: out/, state, refs, corpus db and vault exist."""
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.collection("CHROM", "Chromatography")
    for i, key in enumerate(("K1", "K2", "K3", "K4")):
        z.item(key, added=f"202{i}-01-01T00:00:00Z", collections=("CHROM",) if key != "K4" else ())
    cfg = config(tmp_path)
    code = run_ingest(cfg, Options(limit=4), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert code == 0
    return tmp_path, z, cfg


def _exp(cfg, fake=None, **kw):
    out = io.StringIO()
    opts = {"name": "effort1", "repeats": 2, **kw}
    code = run_experiment(cfg, RunOptions(**opts), extractor=fake or FakeExtractor(), out=out)
    return code, out.getvalue()


HISTORY = "logs/lock_history"     # one file per month in this folder


def _tree(root: Path, skip: str = "") -> Dict[str, Any]:
    """Every file and folder under root (bytes and mtime for files), leaving out `skip`."""
    out: Dict[str, Any] = {}
    for p in sorted(root.rglob("*")):
        rel = p.relative_to(root).as_posix()
        if skip and (rel == skip or rel.startswith(skip + "/")):
            continue
        if rel == HISTORY or rel.startswith(HISTORY + "/"):
            continue      # every lock take and release is appended there
        out[rel] = (p.read_bytes(), p.stat().st_mtime_ns) if p.is_file() else "dir"
    return out


def _keys(fake):
    return [(a[2].split("item_key=")[1]) for a in fake.calls]


def test_nothing_outside_the_experiment_folder_changes(env):
    tmp, z, cfg = env
    before_data, before_vault = _tree(cfg.data_dir, "experiments"), _tree(cfg.vault_root)
    code, text = _exp(cfg, items=["K1", "K2"])
    assert code == 0
    assert _tree(cfg.data_dir, "experiments") == before_data and _tree(cfg.vault_root) == before_vault
    root = cfg.data_dir / "experiments" / "effort1"
    assert sorted(p.name for p in (root / ARM).iterdir()) == [
        "K1.1.json", "K1.1.log", "K1.2.json", "K1.2.log", "K2.1.json", "K2.1.log", "K2.2.json", "K2.2.log"]
    assert not (session_tmp(cfg.data_dir) / "experiments" / root.name).exists() and not (cfg.data_dir / LOCK_NAME).exists()
    lines = [json.loads(x) for x in (root / "manifest.jsonl").read_text().splitlines()]
    assert len(lines) == 4 and {x["outcome"] for x in lines} == {"ok"}
    assert lines[0]["arm"] == ARM and lines[0]["effort"] == "high" and lines[0]["skill_version"] == "0.6.1"
    assert lines[0]["skill_hash"] == skill_hash(SKILL_DIR)


def test_repeat_major_order_and_resume(env):
    tmp, z, cfg = env
    fake = FakeExtractor({"K2": "limit"})
    code, text = _exp(cfg, fake, items=["K1", "K2", "K3"])
    # Repeat 1: K1 ok, then K2 hits the limit and the run stops, with the usage-limit code.
    assert _keys(fake) == ["K1", "K2"] and "Stopped early: usage or rate limit" in text and code == 3
    fake = FakeExtractor()
    code, text = _exp(cfg, fake, items=["K1", "K2", "K3"])
    assert _keys(fake) == ["K2", "K3", "K1", "K2", "K3"] and code == 0   # K1 repeat 1 already done, then repeat 2
    fake = FakeExtractor()
    code, text = _exp(cfg, fake, items=["K1", "K2", "K3"])
    assert fake.calls == [] and "nothing to run" in text and code == 0


def test_three_consecutive_failures_stop(env):
    tmp, z, cfg = env
    fake = FakeExtractor({"K1": "no_json", "K2": "bad_json", "K3": "failed_reply"})
    code, text = _exp(cfg, fake, items=["K1", "K2", "K3", "K4"])
    assert code == 1 and _keys(fake) == ["K1", "K2", "K3"] and "3 consecutive failures" in text
    root = cfg.data_dir / "experiments" / "effort1" / ARM
    assert (root / "_invalid").is_dir() and not (root / "K2.1.json").exists()



def test_refusals_are_recorded_and_do_not_count_toward_the_stop(env):
    # The refused outcome and the stop rule hold in experiment runs.
    tmp, z, cfg = env
    fake = FakeExtractor({"K1": "no_json", "K2": "refusal:TEST0009", "K3": "no_json", "K4": "refusal:TEST0019"})
    code, text = _exp(cfg, fake, items=["K1", "K2", "K3", "K4"], repeats=1)
    assert code == 1                       # K1 and K3 failed
    assert _keys(fake) == ["K1", "K2", "K3", "K4"] and "consecutive" not in text
    lines = [json.loads(x) for x in (cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text().splitlines()]
    assert [x["outcome"] for x in lines] == ["failed", "refused", "failed", "refused"]
    assert "model_refusal_fallback" in lines[1]["reason"]


def test_a_refused_only_run_exits_1(env):
    # A refusal is no clean run, in every experiment arm: a script or the app reads the exit code alone.
    tmp, z, cfg = env
    fake = FakeExtractor({"K1": "refusal:TEST0009"})
    code, text = _exp(cfg, fake, items=["K1"], repeats=1)
    lines = [json.loads(x) for x in (cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text().splitlines()]
    assert [x["outcome"] for x in lines] == ["refused"]
    assert code == 1 and "Stopped early: no" in text


def test_a_json_the_renderer_refuses_fails_an_experiment_session(env):
    # The schema check at classification holds in experiment runs too.
    tmp, z, cfg = env
    code, text = _exp(cfg, FakeExtractor({"K1": "extra_field"}), items=["K1"], repeats=1)
    assert code == 1
    root = cfg.data_dir / "experiments" / "effort1"
    line = json.loads((root / "manifest.jsonl").read_text().splitlines()[-1])
    assert line["outcome"] == "failed" and "key_citations.evidence_location" in line["reason"]
    assert not (root / ARM / "K1.1.json").exists() and list((root / ARM / "_invalid").glob("K1*.json"))

def _writes_into_out(cfg, names):
    """FakeExtractor finds data/ from its cwd, which in an experiment is the experiment folder; this
    wrapper writes into the real data/out/ during the first session, as Finder or a stray write would."""
    fake, done = FakeExtractor(), []

    def run(argv, cwd, log):
        if not done:
            for name in names:
                path = cfg.data_dir / "out" / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text("x")
            done.append(1)
        return fake(argv, cwd, log)
    return run


def test_a_finder_ds_store_in_out_does_not_fail_an_experiment_session(env):
    # The out/ check ignores hidden files in experiment runs too.
    tmp, z, cfg = env
    fake = _writes_into_out(cfg, [".DS_Store", f"{CURRENT}/.DS_Store", f"{CURRENT}/.hidden/x.json"])
    code, text = _exp(cfg, fake, items=["K1", "K2"], repeats=1)
    assert code == 0 and "a protected path changed" not in text
    manifest = cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl"
    assert [json.loads(x)["outcome"] for x in manifest.read_text().splitlines()] == ["ok", "ok"]


def test_a_real_stray_file_still_stops_an_experiment(env):
    tmp, z, cfg = env
    code, text = _exp(cfg, _writes_into_out(cfg, [".DS_Store", f"{CURRENT}/STRAY001.json"]), items=["K1", "K2"], repeats=1)
    assert code == 1 and "a protected path changed" in text and "STRAY001.json" in text and ".DS_Store" not in text


def test_ctrl_c_ends_the_run_with_130_and_keeps_what_was_finished(env):
    tmp, z, cfg = env
    first = FakeExtractor()

    def interrupted_second(argv, cwd, log_path):
        if first.calls:
            raise KeyboardInterrupt
        return first(argv, cwd, log_path)

    code, text = _exp(cfg, interrupted_second, items=["K1", "K2"], repeats=1)
    assert code == 130 and "Interrupted (Ctrl-C)" in text
    lines = (cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text().splitlines()
    assert [json.loads(x)["item_key"] for x in lines] == ["K1"]


def test_a_held_lock_refuses_the_run(env):
    tmp, z, cfg = env
    # A live holder in the lock's own format, so the refusal comes from a held lock, not an unreadable one.
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run elsewhere\n")
    fake = FakeExtractor()
    code, text = _exp(cfg, fake, items=["K1"])
    assert code == 5 and fake.calls == [] and "ingest run elsewhere" in text, text


def test_model_arm_effort_and_mismatch(env):
    tmp, z, cfg = env
    fake = FakeExtractor({"K2": "mismatch"})
    code, text = _exp(cfg, fake, items=["K1", "K2"], repeats=1, model="claude-sonnet-5-5", effort="high")
    root = cfg.data_dir / "experiments" / "effort1"
    assert (root / "claude-sonnet-5-5_high" / "K1.1.json").exists() and fake.efforts == ["high", "high"]
    lines = {x["item_key"]: x for x in map(json.loads, (root / "manifest.jsonl").read_text().splitlines())}
    assert lines["K1"]["outcome"] == "ok" and lines["K2"]["outcome"] == "model_mismatch"
    assert lines["K2"]["models_served"] == ["claude-haiku-5-5"]
    # Arms sit side by side under one name.
    _exp(cfg, items=["K1"], repeats=1, effort="high")
    assert sorted(p.name for p in root.iterdir() if p.is_dir()) == ["claude-opus-5-5_high", "claude-sonnet-5-5_high"]


def test_skill_dir_is_copied_and_hashed_into_the_arm_name(env, tmp_path):
    tmp, z, cfg = env
    lab = tmp_path / "lab-skill"
    shutil.copytree(SKILL_DIR, lab)
    (lab / "NOTES.md").write_text("a lab change\n")
    fake = FakeExtractor()
    code, text = _exp(cfg, fake, items=["K1"], repeats=1, skill_dir=lab)
    arm = f"{ARM}_{skill_hash(lab)[:8]}"
    assert code == 0 and (cfg.data_dir / "experiments" / "effort1" / arm / "K1.1.json").exists()
    assert (fake.cwds[0] / ".claude" / "skills" / "paper-extract").exists() is False   # temp folder gone after
    line = json.loads((cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text())
    assert line["skill_hash"] == skill_hash(lab) and line["skill_dir"] == str(lab.resolve())


def test_session_reads_the_given_skill(env, tmp_path, monkeypatch):
    tmp, z, cfg = env
    lab = tmp_path / "lab-skill"
    shutil.copytree(SKILL_DIR, lab)
    (lab / "NOTES.md").write_text("a lab change\n")
    seen = []

    class Peek(FakeExtractor):
        def __call__(self, argv, cwd, log_path):
            seen.append((cwd / ".claude" / "skills" / "paper-extract" / "NOTES.md").read_text())
            return super().__call__(argv, cwd, log_path)

    _exp(cfg, Peek(), items=["K1"], repeats=1, skill_dir=lab)
    assert seen == ["a lab change\n"]


def test_usage_fields_from_the_result_event_missing_ones_null(env):
    tmp, z, cfg = env
    fake = FakeExtractor()
    fake.usage = {"usage": {"output_tokens": 900, "output_tokens_details": {"thinking_tokens": 300}},
                  "total_cost_usd": 1.25}
    _exp(cfg, fake, items=["K1"], repeats=1)
    line = json.loads((cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text())
    assert (line["output_tokens"], line["thinking_tokens"], line["cost_usd"]) == (900, 300, 1.25)
    assert line["input_tokens"] is None and line["turns"] is None


def test_dry_run_prints_the_plan_and_writes_nothing(env):
    tmp, z, cfg = env
    _exp(cfg, items=["K1"], repeats=1)
    before = _tree(cfg.data_dir)
    fake = FakeExtractor()
    code, text = _exp(cfg, fake, collections=["Chromatography"], repeats=3, dry_run=True)
    assert code == 0 and fake.calls == [] and _tree(cfg.data_dir) == before
    assert f"arm {ARM}" in text and "3 papers x 3 repeats = 9 extractions; 1 already done, 8 to run" in text
    assert "K4" not in text


def test_unknown_item_and_ambiguous_collection(env):
    tmp, z, cfg = env
    code, text = _exp(cfg, items=["K1", "NOPE"], repeats=1, dry_run=True)
    assert "NOPE (not in the Zotero snapshot)" in text
    code, text = _exp(cfg, collections=["Chromatografy"], repeats=1, dry_run=True)
    assert code == 1 and "close matches: Chromatography" in text


# The report, on hand-made runs with known overlaps.

def _record(key: str, cites, results, params) -> Dict[str, Any]:
    r = json.loads(FIXTURE_060.read_text())
    r["source"]["item_key"] = key
    r["key_citations"] = [{"reference_string": c} for c in cites]
    r["quantitative_results"] = [{"claim": "c", "value": v, "units": "mg/mL"} for v in results]
    r["key_parameters"] = [{"name": "p", "value": v, "units": None} for v in params]
    return r


def _put(cfg, arm: str, key: str, n: int, record, outcome="ok", model="claude-opus-5-5", effort="medium"):
    root = cfg.data_dir / "experiments" / "rep"
    (root / arm).mkdir(parents=True, exist_ok=True)
    (root / arm / f"{key}.{n}.json").write_text(json.dumps(record))
    line = {"item_key": key, "repeat": n, "arm": arm, "model_requested": model, "effort": effort,
            "skill_version": "0.6.0", "skill_hash": "ab" * 32, "outcome": outcome, "seconds": 100.0 * n,
            "output_tokens": 1000 * n, "thinking_tokens": None, "cost_usd": 1.0}
    with (root / "manifest.jsonl").open("a") as fh:
        fh.write(json.dumps(line) + "\n")


def test_report_known_overlaps_partial_cells_and_embeddings(env, monkeypatch):
    tmp, z, cfg = env
    high, medium = "claude-opus-5-5_high", "claude-opus-5-5_medium"
    _put(cfg, medium, "K1", 1, _record("K1", ["a", "b", "c"], ["1", "2"], ["x"]))
    _put(cfg, medium, "K1", 2, _record("K1", ["b", "c", "d"], ["2", " 3"], ["X "]))
    _put(cfg, high, "K1", 1, _record("K1", ["a"], ["1", "4"], []), effort="high")
    _put(cfg, high, "K1", 2, _record("K1", ["z"], [], []), outcome="model_mismatch", effort="high")
    before = _tree(cfg.data_dir, "experiments")
    out = io.StringIO()
    assert run_report(cfg, "rep", out, loader=fake_loader) == 0
    assert _tree(cfg.data_dir, "experiments") == before          # the production embedding cache untouched
    root = cfg.data_dir / "experiments" / "rep"
    text = (root / "report.md").read_text()
    assert (root / "embeddings.sqlite").exists()
    # Columns in arm name order: high, then medium. Citations within the medium arm: {a,b,c} vs {b,c,d} = 2/4; the high arm has one ok run, no pair.
    assert "| key citation strings | n/a [0] | 0.50 [1] |" in text
    # Parameters: "x" and "X " normalize to one value: overlap 1.
    assert "| parameter values | n/a [0] | 1.00 [1] |" in text
    # Results coverage: medium runs {1,2}, {2,3} of union {1,2,3}: 2/3 each; arms' unions {1,2,3} and {1,4}
    # of {1,2,3,4}: 0.75 and 0.50.
    assert "| result values, within arm | 1.00 [1] | 0.67 [1] |" in text
    assert "| result values, of all arms | 0.50 [1] | 0.75 [1] |" in text
    assert "model_mismatch 1, ok 1" in text and "Runs: claude-opus-5-5_high [1], claude-opus-5-5_medium [1, 2]" in text
    # Same profile (the fields the profile reads are the fixture's): cosine 1, identical top lists of the 3 others.
    for model in ("allenai/specter2_base", "BAAI/bge-base-en-v1.5"):
        assert f"### {model}" in text
    assert "| cosine between repeats | n/a [0] | 1.000 [1] |" in text
    assert "| top 5 shared between repeats | n/a [0] | 3.0 [1] |" in text
    assert "| claude-opus-5-5_high vs claude-opus-5-5_medium | 1.000 [1] | 1.00 [1] | 3.0 [1] |" in text
    assert "| thinking tokens | n/a [0] | n/a [0] |" in text and "| seconds | 100 [1] | 150 (100 to 200) [2] |" in text
    assert report_mod.REPORT == "report.md"


def test_report_skips_a_model_that_is_not_cached_and_says_so(env, monkeypatch):
    from zotwise.related.embeddings import NotCached
    tmp, z, cfg = env
    medium = "claude-opus-5-5_medium"
    _put(cfg, medium, "K1", 1, _record("K1", ["a"], ["1"], []))
    _put(cfg, medium, "K1", 2, _record("K1", ["a"], ["1"], []))

    def only_bge(c, token):
        # The report never downloads: a model missing from the cache is skipped, the others still run.
        if c.model == "allenai/specter2_base":
            raise NotCached(f"{c.model}: not in the Hugging Face cache")
        return fake_loader(c, token)
    out = io.StringIO()
    assert run_report(cfg, "rep", out, loader=only_bge) == 0
    text = (cfg.data_dir / "experiments" / "rep" / "report.md").read_text()
    assert "### allenai/specter2_base\n\nSkipped: allenai/specter2_base: not in the Hugging Face cache" in text
    assert "### BAAI/bge-base-en-v1.5" in text and "BAAI/bge-base-en-v1.5 cosine between repeats" in text
    assert "allenai/specter2_base cosine between repeats" not in text
    assert "skipped allenai/specter2_base" in out.getvalue()


def test_the_default_report_loader_reads_only_the_cache(monkeypatch):
    from zotwise.experiment import embed as embed_mod
    from zotwise.related import embeddings
    seen = []
    monkeypatch.setattr(embeddings, "load_candidate", lambda c, token, local_only=False: seen.append(local_only))
    embed_mod.cached_candidate(embeddings.BGE_BASE, None)
    assert seen == [True]
    assert report_mod.run_report.__defaults__ == (embed_mod.cached_candidate,)


def test_missing_effort_line_said_when_no_effort_given(env):
    import dataclasses
    tmp, z, cfg = env
    code, text = _exp(dataclasses.replace(cfg, effort_missing=True), items=["K1"], repeats=1, dry_run=True)
    assert "no `effort` line: using high" in text and f"arm {ARM}" in text
    code, text = _exp(dataclasses.replace(cfg, effort_missing=True), items=["K1"], repeats=1, dry_run=True,
                      effort="high")
    assert "no `effort` line" not in text


def test_skill_hash_covers_content_only(tmp_path):
    """PINNED and hidden entries are not skill content, so a lab copy and the
    pinned copy of one version hash alike; any other file changes the hash."""
    lab = tmp_path / "lab"
    lab.mkdir()
    shutil.copyfile(SKILL_DIR / "SKILL.md", lab / "SKILL.md")
    assert (SKILL_DIR / "PINNED").exists() and skill_hash(lab) == skill_hash(SKILL_DIR)
    (lab / ".git").mkdir()
    (lab / ".git" / "HEAD").write_text("ref\n")
    (lab / ".claude").mkdir()
    (lab / ".claude" / "settings.json").write_text("{}\n")
    (lab / "PINNED").write_text("skill-v9 abc\n")
    assert skill_hash(lab) == skill_hash(SKILL_DIR)
    (lab / "sub").mkdir()
    (lab / "sub" / "PINNED").write_text("not top level\n")
    assert skill_hash(lab) != skill_hash(SKILL_DIR)


def test_session_copy_of_the_skill_dir_skips_hidden_entries(env, tmp_path):
    """A lab folder's .git and .claude are not the skill and never reach the session."""
    tmp, z, cfg = env
    lab = tmp_path / "lab-skill"
    shutil.copytree(SKILL_DIR, lab)
    for hidden in (".git/HEAD", ".claude/settings.json", "refs/.DS_Store", "__pycache__/x.pyc"):
        (lab / hidden).parent.mkdir(parents=True, exist_ok=True)
        (lab / hidden).write_text("not skill\n")
    (lab / "refs" / "table.md").write_text("skill content\n")
    seen = []

    class Peek(FakeExtractor):
        def __call__(self, argv, cwd, log_path):
            copy = cwd / ".claude" / "skills" / "paper-extract"
            seen.append(sorted(p.relative_to(copy).as_posix() for p in copy.rglob("*")))
            return super().__call__(argv, cwd, log_path)

    _exp(cfg, Peek(), items=["K1"], repeats=1, skill_dir=lab)
    expected = sorted(p.relative_to(SKILL_DIR).as_posix() for p in SKILL_DIR.rglob("*")) + ["refs", "refs/table.md"]
    assert seen == [sorted(expected)]


def test_ingest_and_experiment_sessions_allow_no_shell_command(env):
    """Neither an ingest nor an experiment session is started with any tool
    allowance, so no Bash command (python3 -m json.tool included) is allowed."""
    tmp, z, cfg = env
    fake = FakeExtractor()
    _exp(cfg, fake, items=["K1"], repeats=1)
    z.item("K5")
    run_ingest(cfg, Options(), fetch=z, extractor=fake, out=io.StringIO(),
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert len(fake.calls) == 2
    for argv in fake.calls:
        assert "--permission-mode" in argv and argv[argv.index("--permission-mode") + 1] == "acceptEdits"
        assert not any(a.startswith("--allowed") or "Bash" in a for a in argv)


def test_two_workers_run_every_session_and_the_manifest_records_the_count(env):
    # Two repeats of one paper may run at once (each has its own temp folder); nothing outside the
    # experiment folder changes, and seconds carry the worker count they were measured under.
    tmp, z, cfg = env
    before_data = _tree(cfg.data_dir, "experiments")
    code, text = _exp(cfg, items=["K1", "K2"], workers=2)
    assert code == 0 and _tree(cfg.data_dir, "experiments") == before_data
    root = cfg.data_dir / "experiments" / "effort1"
    lines = [json.loads(x) for x in (root / "manifest.jsonl").read_text().splitlines()]
    assert sorted((x["item_key"], x["repeat"]) for x in lines) == [("K1", 1), ("K1", 2), ("K2", 1), ("K2", 2)]
    assert {x["outcome"] for x in lines} == {"ok"} and {x["workers"] for x in lines} == {2}
    assert not (session_tmp(cfg.data_dir) / "experiments" / root.name).exists()
    code, text = _exp(cfg, items=["K1"], workers=3, dry_run=True)
    assert "3 workers" in text and "The manifest records the workers" in text


def test_a_usage_limit_stops_the_run_with_exit_3(env):
    # 3, as in every command that starts model work, so a script waits it out instead of reading a failure.
    tmp, z, cfg = env
    code, text = _exp(cfg, FakeExtractor({"K2": "limit"}), items=["K1", "K2", "K3"])
    assert code == 3 and "Stopped early: usage or rate limit" in text


def test_a_stop_signal_ends_the_run_with_128_plus_the_signal_and_keeps_what_was_finished(env):
    import signal
    from zotwise.lock import Interrupted
    tmp, z, cfg = env
    first = FakeExtractor()

    def stopped_second(argv, cwd, log_path):
        if first.calls:
            raise Interrupted(signal.SIGTERM)
        return first(argv, cwd, log_path)

    code, text = _exp(cfg, stopped_second, items=["K1", "K2"], repeats=1)
    assert code == 143 and "Interrupted (" in text and "the same command resumes" in text
    lines = (cfg.data_dir / "experiments" / "effort1" / "manifest.jsonl").read_text().splitlines()
    assert [json.loads(x)["item_key"] for x in lines] == ["K1"]
    assert not (cfg.data_dir / LOCK_NAME).exists()


def test_a_dry_run_takes_no_lock_either(env):
    # The tree above leaves the lock history out (every real run appends to it); a dry run must not append there.
    tmp, z, cfg = env
    _exp(cfg, items=["K1"], repeats=1)
    history = cfg.data_dir / HISTORY
    before = {p.name: p.read_bytes() for p in history.glob("*")} if history.exists() else {}
    code, text = _exp(cfg, FakeExtractor(), collections=["Chromatography"], repeats=3, dry_run=True)
    assert code == 0
    assert ({p.name: p.read_bytes() for p in history.glob("*")} if history.exists() else {}) == before
    assert before, "the real run above should have left lock history lines"
