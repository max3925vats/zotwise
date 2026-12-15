"""parts.tsv in the inputs, and the session reading the part
files it wrote, in order, on every ending. No test runs claude."""

import io
from pathlib import Path

import pytest

from zotwise.consolidate import inputs as inputs_mod
from zotwise.consolidate.inputs import PARTS, PARTS_HEADER, parts_table, read_parts_table
from zotwise.consolidate.run import run_consolidate
from zotwise.consolidate.session import OK, PROPOSALS, REFUSED, USAGE_LIMIT, run_session
from zotwise.ingest import extract as extract_mod

from consolidate_fakes import FakeConsolidate, library


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def test_parts_table_puts_review_pairs_first_then_the_vocabulary():
    # Line counts include each file's header, so pairs and entries start at line 2.
    text = parts_table(review_lines=251, vocabulary_lines=2501)
    rows = [line.split("\t") for line in text.splitlines()]
    assert rows[0] == PARTS_HEADER.split("\t")
    assert rows[1:] == [
        ["1", "part-01.yaml", "review", "2", "101"], ["2", "part-02.yaml", "review", "102", "201"],
        ["3", "part-03.yaml", "review", "202", "251"],
        ["4", "part-04.yaml", "vocabulary", "2", "1001"], ["5", "part-05.yaml", "vocabulary", "1002", "2001"],
        ["6", "part-06.yaml", "vocabulary", "2002", "2501"]]


def test_no_review_pairs_gives_vocabulary_parts_only():
    for review in (0, 1):     # an empty file, or the header alone
        rows = parts_table(review, 1001).splitlines()[1:]
        assert rows == ["1\tpart-01.yaml\tvocabulary\t2\t1001"]


def test_read_parts_table_lists_the_files_in_order(tmp_path: Path):
    (tmp_path / PARTS).write_text(parts_table(3, 12))
    assert read_parts_table(tmp_path / PARTS) == ["part-01.yaml", "part-02.yaml"]
    assert read_parts_table(tmp_path / "missing.tsv") == []


def test_build_inputs_writes_parts_tsv_and_the_dry_run_counts_them(tmp_path: Path, monkeypatch):
    cfg, z, skill = library(tmp_path)
    monkeypatch.setattr(inputs_mod, "VOCABULARY_PER_PART", 4)
    folder = tmp_path / "built"
    sizes = inputs_mod.build_inputs(cfg, folder, None)
    assert [s.name for s in sizes][-1] == PARTS
    vocab = len((folder / "vocabulary.tsv").read_text().splitlines()) - 1
    rows = [r.split("\t") for r in (folder / PARTS).read_text().splitlines()[1:]]
    vocab_rows = [r for r in rows if r[2] == "vocabulary"]
    assert len(vocab_rows) == -(-vocab // 4) and vocab_rows[-1][4] == str(vocab + 1)
    assert [r[1] for r in rows] == [f"part-{n:02d}.yaml" for n in range(1, len(rows) + 1)]
    out = io.StringIO()
    assert run_consolidate(cfg, dry_run=True, out=out, skill_dir=skill) == 0
    review = len(rows) - len(vocab_rows)
    assert f"Parts: {len(rows)} (review {review}, vocabulary {len(vocab_rows)})" in out.getvalue()


def _inputs(tmp_path: Path, parts: int) -> Path:
    folder = tmp_path / "in"
    folder.mkdir(parents=True)
    (folder / "vocabulary.tsv").write_text("canonical\n")
    (folder / PARTS).write_text(parts_table(1, 1 + parts * inputs_mod.VOCABULARY_PER_PART))
    return folder


def _skill(tmp_path: Path) -> Path:
    skill = tmp_path / "skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: consolidate\n---\nfake\n")
    return skill


def _session(tmp_path: Path, fake: FakeConsolidate, parts: int = 3):
    return run_session(_inputs(tmp_path, parts), tmp_path / "tmp", tmp_path / "s.log", [], fake.model, "high", fake,
                       _skill(tmp_path))


def test_the_invocation_names_a_parts_folder_that_exists_before_the_session(tmp_path: Path):
    seen = {}

    class Probe(FakeConsolidate):
        def __call__(self, argv, cwd, log_path):
            prompt = argv[2]
            seen["prompt"] = prompt
            seen["exists"] = (cwd / "proposals").is_dir()
            return super().__call__(argv, cwd, log_path)

    _session(tmp_path, Probe(parts=[]))
    assert ' parts="proposals/"' in seen["prompt"] and ' out="proposals.yaml"' in seen["prompt"]
    assert seen["exists"]


def test_parts_come_back_in_table_order_and_unlisted_files_are_ignored(tmp_path: Path):
    fake = FakeConsolidate(parts=[("part-02.yaml", "[]\n"), ("part-01.yaml", "- a\n"), ("notes.yaml", "x")])
    res = _session(tmp_path, fake)
    assert res.outcome == OK
    assert res.parts == [("part-01.yaml", "- a\n"), ("part-02.yaml", "[]\n")]
    assert res.part_names == ["part-01.yaml", "part-02.yaml", "part-03.yaml"]
    assert not (tmp_path / "tmp").exists()       # the temp folder still goes; the texts came back


def test_a_refusal_keeps_the_parts_written_before_it(tmp_path: Path):
    fake = FakeConsolidate(mode="refused", parts=[("part-01.yaml", "[]\n"), ("part-02.yaml", "[]\n")])
    res = _session(tmp_path, fake)
    assert res.outcome == REFUSED and res.partway
    assert [n for n, _ in res.parts] == ["part-01.yaml", "part-02.yaml"]


def test_a_limit_or_an_error_ending_is_partway_only_on_the_model_asked_for(tmp_path: Path):
    res = _session(tmp_path / "a", FakeConsolidate(mode="limit", parts=[("part-01.yaml", "[]\n")]))
    # A usage limit, so the run exits 3 and waits it out, not 1.
    assert res.outcome == USAGE_LIMIT
    assert res.partway and res.parts == [("part-01.yaml", "[]\n")]
    res = _session(tmp_path / "b", FakeConsolidate(mode="exit_error", parts=[("part-01.yaml", "[]\n")]))
    assert res.outcome == "failed" and res.partway
    res = _session(tmp_path / "c", FakeConsolidate(mode="mismatch", parts=[("part-01.yaml", "[]\n")]))
    assert res.outcome == "failed" and not res.partway


def test_a_skill_before_0_2_0_writing_proposals_yaml_is_one_part(tmp_path: Path):
    res = _session(tmp_path, FakeConsolidate(text="- relate: [a, b]\n"))
    assert res.outcome == OK
    assert res.parts == [(PROPOSALS, "- relate: [a, b]\n")] and res.part_names == [PROPOSALS]
