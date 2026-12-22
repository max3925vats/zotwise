"""`zotwise consolidate` with a fake session. The inputs, the refusals,
the session faults (nothing applied), the apply step, and the pending list round trip (accept, reject,
revert). No test runs claude."""

import contextlib
import io
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.consolidate.apply import accept, reject, revert, review
from zotwise.consolidate.inputs import INPUT_FILES, collected_at, new_entries
from zotwise.consolidate.run import LAST_RUN, last_run, run_consolidate
from zotwise.consolidate.store import append_entries, read_entries, rejected_path, review_path, reverted_path
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME

from consolidate_fakes import FakeConsolidate, library

PROPOSALS = """\
- absorb_into: cluster size dependence of retention
  absorb: [salt expulsion]
  reason: same thing
  evidence: [Fennimore 2001]
  confidence: high
- broader: salt mediated adsorption
  narrower: [pore salt depletion]
  reason: kinds of it
  evidence: [Fennimore 2001]
  confidence: medium
- relate: [mean field theory, gradient lattice salt model]
  reason: alike, distinct
  evidence: [Fennimore 2001]
  confidence: low
- relate: [protein retention on resins, not a concept here]
  reason: x
  evidence: [Fennimore 2001]
  confidence: high
# not decided: none
"""


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    return library(tmp_path)


def _run(cfg, skill, fake=None, dry_run=False, verbose=True):
    # --verbose by default here: these tests read the applied, pending and dropped lists.
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_consolidate(cfg, dry_run=dry_run, extractor=fake or FakeConsolidate(PROPOSALS), out=out,
                               skill_dir=skill, verbose=verbose)
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _tree(root: Path) -> Dict[str, Any]:
    # logs/runs/ left out: every run writes its log there, a dry run too.
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))
            if not p.relative_to(root).as_posix().startswith("logs/runs")}


def test_default_output_counts_and_the_log_holds_the_lists(env):
    # Sizes on one line, counts, the pointer to merges review; the lists only in the log.
    cfg, z, skill = env
    code, text = _run(cfg, skill, verbose=False)
    assert code == 0 and "\nInputs: vocabulary.tsv " in text
    assert "Pending in merges_review.yaml: 2 (zotwise merges review)" in text and "Dropped: 1\n" in text
    assert "not in the vocabulary" not in text and "\n  absorb " not in text
    log = next((cfg.data_dir / "logs" / "runs").glob("*-consolidate.log")).read_text()
    assert "relate protein retention on resins / not a concept here: not in the vocabulary" in log
    assert text.rstrip().splitlines()[-1].startswith("Log: ")


def test_refuses_while_the_skill_is_absent_and_says_why_on_stderr(env, tmp_path, capsys):
    # On the process's own stdout, as on a terminal, so the two streams are read apart: the reason goes to
    # stderr, where a caller piping stdout or running with --quiet still sees it.
    cfg, z, skill = env
    before = _tree(cfg.data_dir)
    code = run_consolidate(cfg, extractor=FakeConsolidate(PROPOSALS), skill_dir=tmp_path / "skill" / "missing")
    got = capsys.readouterr()
    assert code == 1 and "no SKILL.md" in got.err and "not pinned" in got.err
    assert "no SKILL.md" not in got.out
    assert _tree(cfg.data_dir) == before


def test_dry_run_prints_sizes_and_writes_nothing(env, tmp_path):
    cfg, z, skill = env
    before = _tree(cfg.data_dir)
    fake = FakeConsolidate(PROPOSALS)
    code, text = _run(cfg, tmp_path / "skill" / "missing", fake, dry_run=True)   # needs no skill
    assert code == 0 and fake.calls == [] and "DRY RUN" in text
    for name in INPUT_FILES:
        assert name in text
    assert "lines" in text and "tokens" in text
    assert _tree(cfg.data_dir) == before


def test_the_session_gets_the_inputs_the_skill_and_the_configured_model(env):
    cfg, z, skill = env
    fake = FakeConsolidate(PROPOSALS)
    _run(cfg, skill, fake)
    argv, cwd, seen = fake.calls[0], fake.cwds[0], fake.seen[0]
    assert argv[2].startswith('/consolidate "inputs" out="proposals.yaml"')
    assert argv[argv.index("--model") + 1] == cfg.consolidate_model == "claude-opus-5-6"
    assert argv[argv.index("--effort") + 1] == cfg.consolidate_effort == "high"
    assert argv[argv.index("--permission-mode") + 1] == "acceptEdits"
    # Read, Write, and Bash pre-approved for five search commands and cd only.
    assert argv[argv.index("--tools") + 1] == "Read,Write,Bash"
    allowed = argv[argv.index("--allowedTools") + 1:argv.index("--setting-sources")]
    assert allowed == ["Bash(grep:*)", "Bash(head:*)", "Bash(tail:*)", "Bash(wc:*)", "Bash(cut:*)", "Bash(cd:*)"]
    assert set(seen) == set(INPUT_FILES)
    vocab = seen["vocabulary.tsv"].splitlines()
    assert vocab[0] == "canonical\taliases\tkinds\tpapers\tnew" and len(vocab) == 1 + 14   # 14 concepts
    assert "salt expulsion\t\ttopics\t3\tnew" in vocab                          # first run: all new
    assert "## salt expulsion\nNames: salt expulsion\n- K1 2001 | Title of K1 | topics |" \
        in seen["dossier.md"]
    assert seen["decisions.yaml"] == "[]\n" and seen["rejected.yaml"] == "[]\n"
    assert seen["review.tsv"].startswith("left\tright\treason")
    assert not cwd.exists()                                                        # temp folder gone


def test_high_applies_medium_and_low_wait_and_bad_entries_drop(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill)
    assert code == 0
    merges = read_entries(cfg.merges_path)
    run_id = merges[0]["decided_by"].removeprefix("pass2-")
    assert merges == [{"absorb_into": "cluster size dependence of retention",
                       "absorb": ["salt expulsion"], "reason": "same thing", "evidence": ["Fennimore 2001"],
                       "decided_by": f"pass2-{run_id}", "confidence": "high"}]
    pending = read_entries(review_path(cfg))
    assert [p["id"] for p in pending] == [f"{run_id}-1", f"{run_id}-2"]
    assert pending[0]["broader"] == "salt mediated adsorption" and pending[0]["proposed_by"] == f"pass2-{run_id}"
    assert "Proposals: 4: absorb 1 (high 1), broader 1 (medium 1), relate 2 (high 1, low 1)" in text
    assert "Applied to concepts_merges.yaml: 1" in text and "Pending in merges_review.yaml: 2" in text
    assert "Dropped: 1\n  relate protein retention on resins / not a concept here: not in the vocabulary" in text
    assert "cost 0.5 USD" in text
    logs = cfg.data_dir / "logs" / "consolidate"
    assert (logs / f"{run_id}.log").exists() and (logs / f"{run_id}.proposals.yaml").read_text().endswith(PROPOSALS)
    line = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert line["type"] == "consolidate" and line["applied"] == 1 and len(line["dropped"]) == 1
    assert last_run(cfg) is not None and not (cfg.data_dir / LOCK_NAME).exists()


@pytest.mark.parametrize("mode, code, why", [
    ("limit", 3, "usage or rate limit"),
    ("failed_reply", 1, "FAILED: vocabulary.tsv unreadable"),
    ("mismatch", 1, "served by claude-sonnet-5-5"),
    ("no_file", 1, "no part or proposals.yaml written"),
])
def test_a_session_that_did_not_end_ok_applies_nothing(env, mode, code, why):
    # The limit writes no file here; a limit after parts were written applies them (test_consolidate_parts_run).
    cfg, z, skill = env
    got, text = _run(cfg, skill, FakeConsolidate(PROPOSALS, mode))
    assert got == code and why in text
    assert not cfg.merges_path.exists() and not review_path(cfg).exists() and last_run(cfg) is None


@pytest.mark.parametrize("mode, advances", [("exit_error", False), ("refused", True)])
def test_a_stop_after_proposals_yaml_was_written_applies_it(env, mode, advances):
    # What was written before the stop is applied, on the
    # model asked for; a refusal advances the last run, an error does not. Exit codes unchanged.
    cfg, z, skill = env
    got, text = _run(cfg, skill, FakeConsolidate(PROPOSALS, mode))
    assert got == 1 and "Parts: 1 of 1 written; parts 1 of 1 applied" in text
    assert len(read_entries(cfg.merges_path)) == 1 and (last_run(cfg) is not None) == advances


def test_a_write_into_data_during_the_session_fails_the_run(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill, FakeConsolidate(PROPOSALS, "stray", data_dir=cfg.data_dir))
    assert code == 1 and "a protected path changed during the session: concepts_merges.yaml" in text
    assert not review_path(cfg).exists() and last_run(cfg) is None


def test_an_unparseable_file_fails_the_run_and_applies_nothing(env):
    cfg, z, skill = env
    code, text = _run(cfg, skill, FakeConsolidate("- absorb_into: [unclosed\n"))
    assert code == 1 and "does not parse" in text and "nothing applied" in text
    assert not cfg.merges_path.exists() and last_run(cfg) is None


def test_takes_the_library_lock(env):
    cfg, z, skill = env
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run elsewhere\n")
    fake = FakeConsolidate(PROPOSALS)
    code, text = _run(cfg, skill, fake)
    assert code == 5 and "holds" in text and fake.calls == []


def test_new_flag_needs_no_decision_and_a_paper_after_the_last_run(env):
    cfg, z, skill = env
    _run(cfg, skill)                                    # first run: applies the absorb, records its time
    fake = FakeConsolidate("[]\n")
    _run(cfg, skill, fake)
    vocab = fake.seen[0]["vocabulary.tsv"]
    # Nothing arrived since the last run, so nothing is new; the decided entry would not be anyway.
    assert all(not line.endswith("\tnew") for line in vocab.splitlines()[1:])
    assert "decisions.yaml" in fake.seen[0] and "salt expulsion" in fake.seen[0]["decisions.yaml"]


def test_a_restored_json_does_not_make_its_concepts_new(env):
    # A JSON copied back from a backup gets a new file time, but its paper arrived when it was extracted.
    cfg, z, skill = env
    _run(cfg, skill)
    later = datetime.now(timezone.utc).timestamp() + 3600
    for path in cfg.out_dir.rglob("*.json"):
        os.utime(path, (later, later))
    assert list(cfg.out_dir.rglob("*.json"))
    fake = FakeConsolidate("[]\n")
    _run(cfg, skill, fake)
    vocab = fake.seen[0]["vocabulary.tsv"]
    assert all(not line.endswith("\tnew") for line in vocab.splitlines()[1:])


def _weekly_report():
    import importlib.util
    from zotwise.config import REPO_ROOT
    spec = importlib.util.spec_from_file_location("weekly_report", REPO_ROOT / "scripts" / "weekly_report.py")
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(REPO_ROOT / "scripts"))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(REPO_ROOT / "scripts"))
    return module


def test_a_restored_copy_does_not_open_the_weekly_consolidate_gate(env):
    # The JSONs carry the stamp their invocation gave them, which the state database recorded under the run that
    # wrote them, as on a real library. A plain copy back from a backup only moves the file times.
    cfg, z, skill = env
    _run(cfg, skill)
    gate = _weekly_report()._consolidate_new
    later = datetime.now(timezone.utc).timestamp() + 3600
    paths = list(cfg.out_dir.rglob("*.json"))
    assert paths
    for path in paths:
        record = json.loads(path.read_text())
        rows = collected_at(cfg.state_path)
        assert rows[path.stem][0] == record["source"]["extracted_at"]     # the stamps agree
        path.write_text(path.read_text())                                  # copied back
        os.utime(path, (later, later))
    assert gate(cfg) == 0
    # The same files, had they been Batch API replies collected by a run after their stamps, are new by their
    # write time, so the gate is not blind to arrivals.
    conn = st.connect(cfg.state_path)
    collector = datetime.fromtimestamp(later - 60, tz=timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    conn.execute("UPDATE extractions SET run_id = ?", (collector,))
    conn.commit()
    conn.close()
    assert gate(cfg) > 0


def test_a_json_gone_while_the_inputs_are_built_stops_with_its_name(env, monkeypatch):
    from zotwise.consolidate import inputs as inputs_mod
    cfg, z, skill = env
    real = inputs_mod.collect_rows

    def rows_then_gone(paths, *args, **kwargs):
        rows = real(paths, *args, **kwargs)
        paths[0].rename(paths[0].with_suffix(".moved"))        # moved away after the rows were read
        return rows
    monkeypatch.setattr(inputs_mod, "collect_rows", rows_then_gone)
    code, text = _run(cfg, skill, FakeConsolidate("[]\n"), dry_run=True)
    assert code == 1 and ".json" in text and "Traceback" not in text


def test_new_entries_rule():
    class Row:
        def __init__(self, stem):
            self.stem = stem
    t0, t1, t2 = (datetime(2026, 10, d, tzinfo=timezone.utc) for d in (1, 2, 3))
    entries = [{"canonical": "old"}, {"canonical": "fresh"}, {"canonical": "decided", "aliases": ["dec"]}]
    rows = {"old": [Row("A")], "fresh": [Row("A"), Row("B")], "decided": [Row("B")]}
    written = {"A": t0, "B": t2}
    assert new_entries(entries, rows, written, {"dec"}, None) == {"old", "fresh"}
    # fresh's first paper (A) predates the last run, so it is not new; only a first paper after counts.
    assert new_entries(entries, rows, written, set(), t1) == {"decided"}


def test_a_batch_paper_collected_after_a_consolidate_run_counts_from_its_collection(tmp_path: Path):
    """A Batch API reply stamps the record when the request was built; the run that collected it, later, is
    when its concepts entered the vocabulary, so that time counts when it is the later one."""
    from zotwise.consolidate.inputs import _appeared, collected_at
    built = "2026-10-01T09:00:00+00:00"
    path = tmp_path / "out" / "0.6.1" / "K1.json"
    record = {"source": {"extracted_at": built}}
    db = tmp_path / "state.sqlite"
    conn = st.connect(db)
    st.record_extraction(conn, {"run_id": "20261005T120000Z", "item_key": "K1", "json_path": str(path),
                                "models_served": [], "extracted_at": built, "outcome": "ok"})
    conn.close()
    got = collected_at(db)
    assert _appeared(path, record, got.get("K1")) == datetime(2026, 10, 5, 12, 0, tzinfo=timezone.utc)
    # A JSON whose stamp is not the recorded one (copied back from a backup) keeps its own stamp.
    older = {"source": {"extracted_at": "2026-09-01T00:00:00+00:00"}}
    assert _appeared(path, older, got.get("K1")) == datetime(2026, 9, 1, tzinfo=timezone.utc)
    assert collected_at(tmp_path / "none.sqlite") == {}


def test_a_batch_paper_written_during_a_consolidate_run_is_new_by_its_write_time(tmp_path: Path):
    """The collecting run started before a hand consolidate and wrote the JSON while it ran, so the run's start
    is earlier than the consolidate's; the file's write time is the one that counts."""
    from zotwise.consolidate.inputs import _appeared, collected_at
    built = "2026-10-01T09:00:00+00:00"
    path = tmp_path / "out" / "0.6.1" / "K1.json"
    path.parent.mkdir(parents=True)
    path.write_text("{}")
    wrote = datetime(2026, 10, 5, 12, 30, tzinfo=timezone.utc)
    os.utime(path, (wrote.timestamp(), wrote.timestamp()))
    db = tmp_path / "state.sqlite"
    conn = st.connect(db)
    st.record_extraction(conn, {"run_id": "20261005T120000Z", "item_key": "K1", "json_path": str(path),
                                "models_served": [], "extracted_at": built, "outcome": "ok"})
    conn.close()
    consolidate_started = datetime(2026, 10, 5, 12, 10, tzinfo=timezone.utc)
    got = _appeared(path, {"source": {"extracted_at": built}}, collected_at(db).get("K1"))
    assert got == wrote

    class Row:
        stem = "K1"
    # Where "new" is decided: the entry whose first paper is this one is flagged against the consolidate's start.
    entries = [{"canonical": "salt expulsion"}]
    assert new_entries(entries, {"salt expulsion": [Row()]}, {"K1": got}, set(), consolidate_started) == \
        {"salt expulsion"}
    # By the extraction stamp alone it would not be.
    stamp = datetime.fromisoformat(built)
    assert new_entries(entries, {"salt expulsion": [Row()]}, {"K1": stamp}, set(), consolidate_started) == set()


def test_pending_round_trip_accept_reject_revert(env):
    cfg, z, skill = env
    _run(cfg, skill)
    run_id = read_entries(cfg.merges_path)[0]["decided_by"].removeprefix("pass2-")
    out = io.StringIO()
    review(cfg, out)
    assert f"{run_id}-1  broader  salt mediated adsorption broader than pore salt depletion  (medium)" \
        in out.getvalue()
    # Accept: into concepts_merges.yaml as a hand decision, gone from the pending list.
    assert accept(cfg, [f"{run_id}-1"], io.StringIO()) == 0
    merges = read_entries(cfg.merges_path)
    assert merges[-1]["broader"] == "salt mediated adsorption" and merges[-1]["decided_by"] == "owner"
    assert "id" not in merges[-1] and "proposed_by" not in merges[-1]
    assert [p["id"] for p in read_entries(review_path(cfg))] == [f"{run_id}-2"]
    # Reject: into merges_rejected.yaml, which the next run reads and never proposes again.
    assert reject(cfg, [f"{run_id}-2", "nope"], io.StringIO()) == 1          # unknown id named, the rest done
    assert read_entries(review_path(cfg)) == []
    assert read_entries(rejected_path(cfg))[0]["relate"] == ["mean field theory", "gradient lattice salt model"]
    again = FakeConsolidate("- relate: [gradient lattice salt model, mean field theory]\n  evidence: [Fennimore 2001]\n"
                            "  confidence: high\n")
    code, text = _run(cfg, skill, again)
    assert "mean field theory" in again.seen[0]["rejected.yaml"]
    assert "pair already decided in rejected.yaml" in text and len(read_entries(cfg.merges_path)) == 2
    # Revert: the run's own entries leave, hand decisions stay; kept in merges_reverted.yaml.
    out = io.StringIO()
    assert revert(cfg, run_id, out) == 0
    assert "1 from concepts_merges.yaml, 0 from merges_review.yaml" in out.getvalue()
    assert [m["decided_by"] for m in read_entries(cfg.merges_path)] == ["owner"]
    assert read_entries(reverted_path(cfg))[0]["absorb"] == ["salt expulsion"]
    assert revert(cfg, run_id, io.StringIO()) == 1


def test_revert_also_takes_the_run_pending_entries_out(env):
    cfg, z, skill = env
    _run(cfg, skill)
    run_id = read_entries(cfg.merges_path)[0]["decided_by"].removeprefix("pass2-")
    other = {"id": "OTHER-1", "proposed_by": "pass2-OTHER", "relate": ["a", "b"], "evidence": ["x"],
             "confidence": "low"}
    append_entries(review_path(cfg), [other])
    pending_before = [e for e in read_entries(review_path(cfg)) if e["proposed_by"] == f"pass2-{run_id}"]
    assert len(pending_before) == 2
    out = io.StringIO()
    assert revert(cfg, run_id, out) == 0
    assert "1 from concepts_merges.yaml, 2 from merges_review.yaml" in out.getvalue()
    assert read_entries(cfg.merges_path) == []
    assert read_entries(review_path(cfg)) == [other]          # another run's pending entry stays
    kept = read_entries(reverted_path(cfg))
    assert [e.get("decided_by") or e.get("id") for e in kept] == [f"pass2-{run_id}", f"{run_id}-1", f"{run_id}-2"]
    assert all("reverted_at" in e for e in kept)
    assert revert(cfg, run_id, io.StringIO()) == 1


def test_accept_rechecks_against_decisions_as_they_stand(env, capsys):
    cfg, z, skill = env
    _run(cfg, skill)
    run_id = read_entries(cfg.merges_path)[0]["decided_by"].removeprefix("pass2-")
    # The pair was decided by hand meanwhile, in a file an earlier version wrote, whose hand decisions name the
    # owner by first name; the pending relate now repeats it.
    with cfg.merges_path.open("a") as fh:
        fh.write("- relate: [mean field theory, gradient lattice salt model]\n  decided_by: alex\n")
    capsys.readouterr()
    assert accept(cfg, [f"{run_id}-2"], sys.stdout) == 1
    got = capsys.readouterr()
    # The line that explains the exit code goes to stderr, where a piped caller sees it.
    assert "Kept pending" in got.err and "Kept pending" not in got.out
    assert [p["id"] for p in read_entries(review_path(cfg))] == [f"{run_id}-1", f"{run_id}-2"]


def test_accept_after_an_interrupted_accept_finishes_it(env):
    cfg, z, skill = env
    _run(cfg, skill)
    run_id = read_entries(cfg.merges_path)[0]["decided_by"].removeprefix("pass2-")
    # An accept stopped between writing the merges file and the pending list: the entry is in both.
    assert accept(cfg, [f"{run_id}-1"], io.StringIO()) == 0
    merges = read_entries(cfg.merges_path)
    pending = read_entries(review_path(cfg))
    pending_entry = {"id": f"{run_id}-1", "proposed_by": f"pass2-{run_id}",
                     **{k: v for k, v in merges[-1].items() if k != "decided_by"}}
    append_entries(review_path(cfg), [pending_entry])
    assert len(read_entries(review_path(cfg))) == len(pending) + 1
    out = io.StringIO()
    assert accept(cfg, [f"{run_id}-1"], out) == 0, out.getvalue()
    assert "Kept pending" not in out.getvalue()
    assert read_entries(review_path(cfg)) == pending
    assert read_entries(cfg.merges_path) == merges          # not written twice


def test_reject_after_an_interrupted_reject_finishes_it(env):
    cfg, z, skill = env
    _run(cfg, skill)
    run_id = read_entries(cfg.merges_path)[0]["decided_by"].removeprefix("pass2-")
    entry = next(e for e in read_entries(review_path(cfg)) if e["id"] == f"{run_id}-2")
    # A reject stopped between writing merges_rejected.yaml and the pending list: the entry is in both.
    append_entries(rejected_path(cfg), [{**entry, "rejected_at": "2026-12-01T00:00:00+00:00"}])
    rejected = read_entries(rejected_path(cfg))
    out = io.StringIO()
    assert reject(cfg, [f"{run_id}-2"], out) == 0, out.getvalue()
    assert "already in the rejected file" in out.getvalue()
    assert [p["id"] for p in read_entries(review_path(cfg))] == [f"{run_id}-1"]
    assert read_entries(rejected_path(cfg)) == rejected          # not written twice


def test_last_run_is_recorded_in_state(env):
    cfg, z, skill = env
    _run(cfg, skill)
    conn = st.connect(cfg.state_path)
    assert st.get_meta(conn, LAST_RUN).endswith("+00:00")
    conn.close()


def test_dry_run_prints_what_one_batch_request_would_need(env):
    """Consolidate runs on the subscription only; the dry run keeps the size measurement."""
    cfg, z, skill = env
    code, text = _run(cfg, skill, FakeConsolidate(PROPOSALS), dry_run=True)
    assert code == 0 and "One Batch API request would hold: system about" in text and "subscription only" in text


# A model reply that puts a number where a concept name belongs: the proposal is dropped with its reason,
# the report names it, and the run log line is written.
NUMBERED = PROPOSALS + """\
- absorb_into: cluster size dependence of retention
  absorb: [3]
  reason: an int in the absorb list
  evidence: [Fennimore 2001]
  confidence: high
- absorb_into: 7
  absorb: [salt expulsion]
  reason: an int as the survivor
  evidence: [Fennimore 2001]
  confidence: high
- broader: 5
  narrower: [pore salt depletion, 2]
  reason: ints on both sides
  evidence: [Fennimore 2001]
  confidence: medium
- relate: [mean field theory, 4]
  reason: an int to relate
  evidence: [Fennimore 2001]
  confidence: low
- absorb_into: salt mediated adsorption
  absorb: [1,2-diaminoethane]
  reason: an unquoted comma, as a model wrote it
  evidence: [Fennimore 2001]
  confidence: high
- absorb_into: salt mediated adsorption
  absorb: [[pore salt depletion], ~]
  reason: a nested list and a null
  evidence: [Fennimore 2001]
  confidence: high
- broader: salt mediated adsorption
  reason: no narrower key at all
  evidence: [Fennimore 2001]
  confidence: high
- just a string where an entry belongs
"""


@pytest.mark.parametrize("verbose", [True, False])
def test_a_proposal_with_a_number_for_a_name_is_dropped_and_the_run_finishes(env, verbose):
    cfg, z, skill = env
    code, text = _run(cfg, skill, FakeConsolidate(NUMBERED), verbose=verbose)
    assert code == 0, text
    assert "Dropped: 9" in text
    if verbose:
        why = "a name is not text (an unquoted comma in a list?)"
        assert f"  absorb 3 into cluster size dependence of retention: {why}" in text
        assert f"  absorb salt expulsion into 7: {why}" in text
        assert f"  5 broader than pore salt depletion, 2: {why}" in text
        assert f"  relate mean field theory / 4: {why}" in text
        assert f"  absorb 1, 2-diaminoethane into salt mediated adsorption: {why}" in text
        assert "broader needs a narrower list" in text and "not a mapping" in text
    # Only the clean high entry is applied, and nothing with a number reaches the pending list.
    assert len(read_entries(cfg.merges_path)) == 1
    assert all(isinstance(n, str) for e in read_entries(review_path(cfg)) for n in e.get("relate", []))
    line = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert line["type"] == "consolidate" and line["outcome"] == "ok" and len(line["dropped"]) == 9
    assert last_run(cfg) is not None


def test_a_report_that_fails_to_build_still_leaves_the_run_log_line(env, monkeypatch):
    from zotwise.consolidate import run as run_mod

    def broken(*args, **kwargs):
        raise TypeError("report broke")
    monkeypatch.setattr(run_mod, "report_text", broken)
    cfg, z, skill = env
    with pytest.raises(TypeError):
        _run(cfg, skill)
    line = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    assert line["type"] == "consolidate" and line["applied"] == 1 and len(line["dropped"]) == 1


def test_merges_review_prints_a_hand_edited_entry_of_any_shape(env):
    # merges_review.yaml is a file people edit by hand; a number or null in it must not stop the listing.
    cfg, z, skill = env
    append_entries(review_path(cfg), [{"id": "x-1", "absorb_into": 7, "absorb": [1, None], "evidence": [3],
                                       "confidence": None}, {"id": "x-2", "relate": None, "evidence": "one"}])
    out = io.StringIO()
    assert review(cfg, out) == 0
    text = out.getvalue()
    assert "Pending: 2" in text and "absorb 1, None into 7" in text and "[3]" in text and "[one]" in text
