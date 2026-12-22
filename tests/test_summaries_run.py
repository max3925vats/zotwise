"""`zotwise summaries` with a fake session. The refusal, the dry run, a
real run end to end (store, hubs, database), refresh and supersede, a dropped part keeping its previous text,
the stop rules and exit codes, and `summaries status`. No test runs claude."""

import contextlib
import io
import json
import os
import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.render_step import fingerprint_for
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
from zotwise.refs.graph import load_view
from zotwise.render.zotero_meta import load_snapshot
from zotwise.summaries import inputs as inputs_mod
from zotwise.summaries.command import run_status
from zotwise.summaries.run import EXIT_LIMIT, EXIT_OK, EXIT_STOP, SummaryOptions, run_summaries
from zotwise.summaries.store import read_current

from summaries_fakes import FakeSummarize, add, default_make, library

CONCEPT = "two field salt theory"
CONCEPT_KEY = "two field salt theory"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    return library(tmp_path)


def _run(cfg, skill, fake=None, **opts):
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_summaries(cfg, SummaryOptions(**opts), extractor=fake or FakeSummarize(data_dir=cfg.data_dir),
                             out=out, skill_dir=skill, verbose=True)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _hub(cfg, name: str = CONCEPT) -> str:
    return (cfg.vault_root / "Literature" / "Connections" / "Concepts" / f"{name}.md").read_text()


def _rows(cfg) -> list:
    conn = sqlite3.connect(cfg.summaries_path)
    try:
        return conn.execute("SELECT concept_key, part, superseded_at FROM texts ORDER BY id").fetchall()
    finally:
        conn.close()


def _tree(root: Path) -> Dict[str, Any]:
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))
            if not p.relative_to(root).as_posix().startswith("logs/runs")}


def test_refuses_until_the_skill_is_pinned_and_writes_nothing(env, tmp_path):
    cfg, z, skill = env
    before = _tree(cfg.data_dir)
    code, text = _run(cfg, tmp_path / "skill" / "missing")
    assert code == EXIT_STOP and "summarize-concepts skill is not pinned yet" in text and "--dry-run" in text
    assert _tree(cfg.data_dir) == before


def test_dry_run_lists_what_is_due_and_writes_only_its_log(env, tmp_path):
    cfg, z, skill = env
    before = _tree(cfg.data_dir)
    code, text = _run(cfg, tmp_path / "skill" / "missing", dry_run=True)
    assert code == EXIT_OK and "DRY RUN" in text
    assert "Concepts with 3 or more papers: 14; due: 14 (explainer new (short) 14, summary new 14)" in text
    assert "Batches: 1 (14 concepts ~" in text
    assert f"  {CONCEPT}" in text and "summary new, explainer new (short)" in text
    assert _tree(cfg.data_dir) == before
    assert any((cfg.data_dir / "logs" / "runs").glob("*summaries-dry-run.log"))


def test_a_run_stores_renders_and_builds_the_database(env):
    cfg, z, skill = env
    fp_before = fingerprint_for(cfg, {"items": list(load_snapshot(cfg.zotero_out_dir / "inventory.json").values())},
                                load_view(cfg.state_path, cfg.refs_dir))
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK and "14 summaries and 14 explainers stored" in text
    # Read and Write only, the isolation options, the pinned model and effort.
    argv = fake.calls[0]
    assert argv[argv.index("--tools") + 1] == "Read,Write" and "--allowedTools" not in argv
    assert "--strict-mcp-config" in argv and argv[argv.index("--model") + 1] == cfg.summary_model
    # concepts.tsv, one packet per concept, no previous/ for a new summary.
    seen = fake.seen[0]
    assert seen["concepts.tsv"].splitlines()[0].split("\t")[:7] == [
        "concept_key", "canonical", "aliases", "kinds", "papers", "due", "explainer_tier"]
    packet = seen[f"packets/{CONCEPT_KEY.replace(' ', '-')}.md"]
    assert "## K1\nLabel: K1 2001\nYear: 2001\nTitle: Title of K1\nStudy type:" in packet and "Used as: " in packet
    assert not any(name.startswith("previous/") for name in seen)
    current = read_current(cfg.summaries_path)
    assert len(current.keys()) == 14 and current.get(CONCEPT_KEY, "summary").papers == ("K1", "K2", "K3")
    hub = _hub(cfg)
    assert hub.index("## Connections") < hub.index("## Summary") < hub.index("> [!info]- Background") \
        < hub.index("## Papers (3)")
    assert "([[Literature/Extractions/K1 - 2001|K1 2001]], [[Literature/Extractions/K3 - 2001|K3 2001]])" in hub
    conn = sqlite3.connect(cfg.corpus_db_path)
    try:
        assert conn.execute("SELECT count(*) FROM concept_summaries").fetchone()[0] == 14
        hit = conn.execute("SELECT concept_key, part FROM concept_fts WHERE concept_fts MATCH 'drying' "
                           "AND part = 'summary' LIMIT 1").fetchone()
        assert hit is not None
        assert conn.execute("SELECT count(*) FROM concept_fts WHERE part = 'explainer'").fetchone()[0] == 14
    finally:
        conn.close()
    fp_after = fingerprint_for(cfg, {"items": list(load_snapshot(cfg.zotero_out_dir / "inventory.json").values())},
                               load_view(cfg.state_path, cfg.refs_dir))
    assert fp_after != fp_before
    line = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert line["type"] == "summaries" and line["summaries"] == 14 and line["batches_ok"] == 1
    # Nothing is due afterwards: no session at all.
    again = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, again)
    assert code == EXIT_OK and again.calls == [] and "0 of 0 due" in text


def test_two_new_papers_refresh_the_summary_and_lift_the_explainer_to_long(env):
    cfg, z, skill = env
    assert _run(cfg, skill)[0] == EXIT_OK
    add(cfg, z, ["K4", "K5"])
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK
    row = fake.seen[0]["concepts.tsv"].splitlines()[1].split("\t")
    assert row[4:7] == ["5", "both", "long"]
    assert any(name.startswith("previous/") for name in fake.seen[0])
    current = read_current(cfg.summaries_path)
    assert current.get(CONCEPT_KEY, "explainer").explainer_kind == "long"
    assert len(current.get(CONCEPT_KEY, "summary").papers) == 5
    # Superseded rows are kept, never deleted.
    rows = [r for r in _rows(cfg) if r[0] == CONCEPT_KEY]
    assert len(rows) == 4 and sum(1 for r in rows if r[2] is not None) == 2
    assert "*From 5 papers," in _hub(cfg) and "> ### What it is" in _hub(cfg)


def test_a_failed_part_keeps_its_previous_text(env):
    cfg, z, skill = env
    assert _run(cfg, skill)[0] == EXIT_OK
    before = read_current(cfg.summaries_path).get(CONCEPT_KEY, "summary")

    def bad_summary(row, keys):
        entry = default_make(row, keys)
        entry["roles"] = ["no citation here"]
        return entry
    code, text = _run(cfg, skill, FakeSummarize(make=bad_summary), concepts=[CONCEPT], explainers=True)
    assert code == EXIT_OK and "1 parts dropped" in text and "a roles bullet has no citation" in text
    after = read_current(cfg.summaries_path)
    assert after.get(CONCEPT_KEY, "summary") == before
    parts = [r[1] for r in _rows(cfg) if r[0] == CONCEPT_KEY]
    assert parts.count("summary") == 1 and parts.count("explainer") == 2


def test_a_part_off_its_length_target_is_stored_rendered_and_listed(env):
    cfg, z, skill = env

    def short_explainer(row, keys):
        entry = default_make(row, keys)
        if row["canonical"] == CONCEPT:
            entry["explainer"] = "A brief note on the theory."
        return entry
    code, text = _run(cfg, skill, FakeSummarize(make=short_explainer, data_dir=cfg.data_dir))
    assert code == EXIT_OK and "0 parts dropped" in text
    assert "Stored off the length target: 1" in text
    assert f"{CONCEPT} explainer: short explainer of 6 words, outside 60 to 220" in text
    assert read_current(cfg.summaries_path).get(CONCEPT_KEY, "explainer") is not None
    assert "A brief note on the theory." in _hub(cfg)
    logged = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert logged["off_length"] == [f"{CONCEPT} explainer: short explainer of 6 words, outside 60 to 220"]


def test_a_usage_limit_stops_and_keeps_the_batches_before_it(env, monkeypatch):
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 5)
    fake = FakeSummarize(modes=["ok", "limit"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_LIMIT and len(fake.calls) == 2 and "Stopped: usage or rate limit at batch 2" in text
    assert len(read_current(cfg.summaries_path).keys()) == 5


def test_three_consecutive_failed_batches_stop(env, monkeypatch):
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 3)
    fake = FakeSummarize(modes=["failed_reply", "mismatch", "bad_yaml", "ok", "ok"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_STOP and len(fake.calls) == 3 and "3 consecutive failed batches" in text
    assert "asked for claude-opus-5-6, served by claude-sonnet-5-5" in text and "does not parse" in text
    assert read_current(cfg.summaries_path).keys() == []


def test_a_failed_batch_between_good_ones_does_not_stop(env, monkeypatch):
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 5)
    code, text = _run(cfg, skill, FakeSummarize(modes=["ok", "no_file", "ok"], data_dir=cfg.data_dir))
    assert code == EXIT_OK and "2 of 3 batches ok" in text and "no summaries.yaml written" in text
    assert len(read_current(cfg.summaries_path).keys()) == 9


def test_refused_batches_store_nothing_and_do_not_stop(env, monkeypatch):
    # Reported as refused, apart from failures, nothing stored.
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 3)
    fake = FakeSummarize(modes=["refused", "refused", "refused", "ok", "ok"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK and len(fake.calls) == 5 and "Refused batches: 3" in text and "Failed batches" not in text
    assert "refused        batch 1/5" in text and "model_refusal_fallback" in text
    assert not list((cfg.data_dir / "logs" / "summaries").glob("*-1.summaries.yaml"))


def test_a_session_writing_into_data_stops_the_run(env, monkeypatch):
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 5)
    fake = FakeSummarize(mode="stray", data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_STOP and len(fake.calls) == 1 and "a protected path changed during the session" in text
    assert read_current(cfg.summaries_path).keys() == []


def test_limit_caps_the_concepts_in_one_run(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill, limit=4)
    assert code == EXIT_OK and "4 of 14 due" in text and len(read_current(cfg.summaries_path).keys()) == 4


def test_takes_the_library_lock(env):
    cfg, z, skill = env
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run elsewhere\n")
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == 5 and fake.calls == []


def test_status_counts_qualifying_stored_and_due(env):
    cfg, z, skill = env
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert "(none yet)" in text and "Concepts qualifying (3 or more papers): 14, of which 0 with 5" in text
    assert "Due: 14 concepts (explainer new (short) 14, summary new 14)" in text and "Oldest summary: none" in text
    _run(cfg, skill, limit=2)
    out = io.StringIO()
    run_status(cfg, out)
    text = out.getvalue()
    assert "With a library summary: 2" in text and "With an explainer: short 2 (2)" in text
    assert "Due: 12 concepts" in text and "Oldest summary: " in text and "none" not in text.split("Oldest summary: ")[1].splitlines()[0]


def test_stored_text_follows_its_concept_into_a_merge_and_nothing_is_due_for_it(env):
    # The text of "salt expulsion" stays with its concept when the name becomes an alias of
    # "pore salt depletion", which had none; the same papers, so nothing is due for it.
    cfg, z, skill = env
    assert _run(cfg, skill, concepts=["salt expulsion"])[0] == EXIT_OK
    cfg.merges_path.write_text("- absorb_into: pore salt depletion\n  absorb: [salt expulsion]\n")
    add(cfg, z, ())   # an ingest with nothing new still renders: the merges file changed the fingerprint
    code, text = _run(cfg, skill, dry_run=True)
    assert "Stored text to follow a renamed concept: 1" in text and "  pore salt depletion " not in text
    fake = FakeSummarize(data_dir=cfg.data_dir)
    assert _run(cfg, skill, fake)[0] == EXIT_OK
    assert "pore salt depletion" not in fake.seen[0]["concepts.tsv"]
    assert read_current(cfg.summaries_path).get("pore salt depletion", "summary") is not None
    assert "## Summary" in _hub(cfg, "pore salt depletion")
    # The whole history moved with it, and the current rows carry the name they render under.
    assert {r[0] for r in _rows(cfg)} == set(read_current(cfg.summaries_path).keys())
    assert read_current(cfg.summaries_path).get("pore salt depletion", "summary").canonical == "pore salt depletion"


def test_a_run_where_every_part_fails_creates_no_store(env):
    cfg, z, skill = env

    def bad(row, keys):
        return {"concept_key": row["concept_key"], "skipped": "cannot"}
    code, text = _run(cfg, skill, FakeSummarize(make=bad, data_dir=cfg.data_dir))
    assert code == EXIT_OK and "14 skipped" in text and not cfg.summaries_path.exists()


def test_dry_run_lines_stay_aligned_with_a_long_concept_name():
    # A long name is cut with an ellipsis at a fixed width, so every row's columns line up.
    from types import SimpleNamespace
    from zotwise.summaries.run import NAME_WIDTH, due_lines

    def row(name: str) -> Any:
        due = SimpleNamespace(concept=SimpleNamespace(canonical=name, count=12),
                              reason=lambda: "summary new, explainer new (long)")
        return SimpleNamespace(due=due, tokens=5000)
    long_name = "information theory model of salt mediated binding in confined aqueous systems"
    lines = due_lines([row("phenyl agarose resin"), row(long_name)])
    assert len({line.index(" papers") for line in lines}) == 1
    assert ("  " + long_name[:NAME_WIDTH - 1] + "…  ") in lines[1] and long_name not in lines[1]
    assert due_lines([row("phenyl agarose resin")])[0].startswith("  phenyl agarose resin    12 papers")


def test_dry_run_token_column_lines_up_past_a_long_reason():
    # A reason longer than 40 characters widens the reason column for every row; none is cut.
    from types import SimpleNamespace
    from zotwise.summaries.run import due_lines

    def row(name: str, reason: str) -> Any:
        due = SimpleNamespace(concept=SimpleNamespace(canonical=name, count=12), reason=lambda: reason)
        return SimpleNamespace(due=due, tokens=5000)
    long_reason = "summary refresh (+12 papers), explainer new (short)"
    assert len(long_reason) > 40
    lines = due_lines([row("phenyl agarose resin", "summary new"), row("ice", long_reason)])
    assert len({line.index("~") for line in lines}) == 1
    assert long_reason + "  ~5000 tokens" in lines[1]


# Refused on a model

def _marks(cfg) -> list:
    from zotwise.summaries.store import read_refused
    return [(m.concept_key, m.model) for m in read_refused(cfg.summaries_path)]


def _refused_once(env, monkeypatch):
    """A run whose first batch of 3 is refused and whose others are stored: (cfg, skill, the refused names)."""
    cfg, z, skill = env
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 3)
    fake = FakeSummarize(modes=["refused", "ok", "ok", "ok", "ok"], data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK and "Refused batches: 1" in text
    refused = [line.split("\t")[1] for line in fake.seen[0]["concepts.tsv"].splitlines()[1:]]
    assert len(refused) == 3
    return cfg, skill, refused


def test_a_refused_batch_marks_its_concepts_and_the_next_run_skips_them(env, monkeypatch):
    cfg, skill, refused = _refused_once(env, monkeypatch)
    model = cfg.summary_model
    assert len(_marks(cfg)) == 3 and {m[1] for m in _marks(cfg)} == {model}
    # Still due, but a plain run on the same model leaves them out and lists them.
    code, text = _run(cfg, skill, dry_run=True)
    assert f"Skipped, refused on {model} before: 3" in text and "due: 0" in text
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake)
    assert code == EXIT_OK and fake.calls == [] and f"Skipped, refused on {model} before: 3" in text
    assert all(f"  {n}" in text for n in refused)
    logged = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert sorted(logged["skipped_refused"]) == sorted(refused) and logged["concepts_ok"] == 0
    # --all skips them too: only a named concept runs.
    code, text = _run(cfg, skill, FakeSummarize(data_dir=cfg.data_dir), every=True, dry_run=True)
    assert f"Skipped, refused on {model} before: 3" in text
    # Another model is not held by these marks.
    code, text = _run(cfg, skill, dry_run=True, model="claude-opus-5")
    assert "Skipped, refused" not in text and "due: 3" in text


def test_concepts_runs_a_marked_concept_and_an_ok_result_clears_the_mark(env, monkeypatch):
    cfg, skill, refused = _refused_once(env, monkeypatch)
    name = refused[0]
    fake = FakeSummarize(data_dir=cfg.data_dir)
    code, text = _run(cfg, skill, fake, concepts=[name])
    assert code == EXIT_OK and len(fake.calls) == 1 and "Skipped, refused" not in text
    # Whatever is due for it, summary and explainer, in the one command.
    row = fake.seen[0]["concepts.tsv"].splitlines()[1].split("\t")
    assert row[1] == name and row[5] == "both"
    assert len(_marks(cfg)) == 2
    stored = set(read_current(cfg.summaries_path).keys())
    assert not any(m[0] in stored for m in _marks(cfg))
    logged = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert logged["concepts_ok"] == 1


def test_a_refused_named_concept_stays_marked(env, monkeypatch):
    cfg, skill, refused = _refused_once(env, monkeypatch)
    code, text = _run(cfg, skill, FakeSummarize(mode="refused", data_dir=cfg.data_dir), concepts=[refused[0]])
    assert code == EXIT_OK and "Refused batches: 1" in text and len(_marks(cfg)) == 3


def test_status_lists_marked_concepts_with_the_retry_command(env, monkeypatch):
    cfg, skill, refused = _refused_once(env, monkeypatch)
    out = io.StringIO()
    assert run_status(cfg, out) == 0
    text = out.getvalue()
    assert f"Refused on a model: 3 concepts\n  on {cfg.summary_model}: 3" in text
    names = " ".join(f'"{n}"' for n in sorted(refused))
    assert f"  retry: uv run zotwise summaries --concepts {names} --model claude-opus-5\n" in text
    # Due is what a run would send: a run on the same model holds the marked concepts back, and so does Due.
    assert "Due: 0 concepts" in text
    assert f"Skipped, refused on {cfg.summary_model} before: 3" in text


def test_status_says_none_without_marks(env):
    cfg, z, skill = env
    out = io.StringIO()
    run_status(cfg, out)
    assert "Refused on a model: none" in out.getvalue()


def test_marks_table_is_added_to_an_older_store_in_place(env):
    cfg, z, skill = env
    _run(cfg, skill, limit=2)
    conn = sqlite3.connect(cfg.summaries_path)
    conn.execute("DROP TABLE refused")
    conn.commit()
    conn.close()
    before = _rows(cfg)
    from zotwise.summaries.store import connect, mark_refused
    conn = connect(cfg.summaries_path)
    mark_refused(conn, {"x": "x"}, "m", "r")
    conn.commit()
    conn.close()
    assert _rows(cfg) == before and _marks(cfg) == [("x", "m")]


def test_retry_command_quotes_names_for_the_shell():
    from zotwise.summaries.refused import status_lines
    from zotwise.summaries.store import Refused
    lines = status_lines([Refused("a", "claude-opus-5-5", 'say "hi" $HOME', "r", "2026-11-18T00:00:00+00:00"),
                          Refused("b", "claude-opus-5", "plain", "r", "2026-11-18T00:00:00+00:00")])
    assert '  retry: uv run zotwise summaries --concepts "say \\"hi\\" \\$HOME" --model claude-opus-5' in lines
    assert '  retry with another model: uv run zotwise summaries --concepts "plain" --model MODEL' in lines


def test_the_retry_model_is_the_first_listed_one_that_has_not_refused_the_concept():
    from zotwise.summaries.refused import retry_model, status_lines
    from zotwise.summaries.store import Refused

    def mark(key, model):
        return Refused(key, model, key, "r", "2026-11-18T00:00:00+00:00")

    two = (("claude-opus-5-5", "high"), ("claude-opus-5", "high"))
    lines = status_lines([mark("a", "claude-opus-5-6"), mark("b", "claude-opus-5-6"), mark("b", "claude-opus-5-5")], two)
    retry = "  retry: uv run zotwise summaries --concepts"
    # Two concepts refused on one model can need different models next.
    assert [x for x in lines if "retry" in x] == [f'{retry} "b" --model claude-opus-5',
                                                 f'{retry} "a" --model claude-opus-5-5',
                                                 f'{retry} "b" --model claude-opus-5']
    # Refused by every listed model: the last one.
    assert retry_model(two, {"claude-opus-5-5", "claude-opus-5"}) == "claude-opus-5"
    assert retry_model((), {"claude-opus-5-5"}) == "claude-opus-5"
    # A part of the marks, as the weekly note shows: the rest still count for what to retry on.
    part = [mark("b", "claude-opus-5-6")]
    assert status_lines(part, two, [*part, mark("b", "claude-opus-5-5")])[-1] == f'{retry} "b" --model claude-opus-5'


def test_a_json_moved_away_while_the_library_is_read_is_skipped(env, monkeypatch, caplog):
    from zotwise.summaries import library as library_mod
    cfg, z, skill = env
    real = library_mod.collect_rows
    gone = []

    def rows_then_gone(paths, *args, **kwargs):
        rows = real(paths, *args, **kwargs)
        paths[0].rename(paths[0].with_suffix(".moved"))        # moved away after the rows were read
        gone.append(paths[0].stem)
        return rows
    monkeypatch.setattr(library_mod, "collect_rows", rows_then_gone)
    with caplog.at_level("WARNING", logger="zotwise.summaries.library"):
        lib = library_mod.load_library(cfg)
    assert gone[0] not in lib.papers and lib.papers
    assert all(gone[0] not in c.papers for c in lib.concepts.values())
    assert any(gone[0] in r.getMessage() for r in caplog.records)
    out = io.StringIO()
    assert run_status(cfg, out) == 0
