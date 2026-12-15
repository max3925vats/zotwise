"""The session's absorb_into is the surviving name. Code does
not pick it; an absorb entry is still read as a group for the experiment report."""

import io
from pathlib import Path

import pytest

from zotwise.consolidate.groups import group_of, vocabulary_tsv
from zotwise.consolidate.run import run_consolidate
from zotwise.consolidate.store import read_entries, review_path
from zotwise.ingest import extract as extract_mod

from consolidate_fakes import FakeConsolidate, library


def test_group_of_is_the_target_then_the_absorbed_names_once():
    assert group_of({"absorb_into": "x", "absorb": ["y", "x", "y"]}) == ["x", "y"]


def test_vocabulary_tsv_reads_back_names_aliases_and_papers(tmp_path):
    path = tmp_path / "vocabulary.tsv"
    path.write_text("canonical\taliases\tkinds\tpapers\tnew\nsize exclusion chromatography\tSEC; GF\tmethods\t5\tnew\n"
                    "x\t\ttopics\t\t\n", encoding="utf-8")
    assert vocabulary_tsv(path) == [{"canonical": "size exclusion chromatography", "aliases": ["SEC", "GF"], "papers": 5},
                                    {"canonical": "x", "aliases": [], "papers": 0}]


# The apply step, end to end with a fake session: the session's absorb_into survives, whatever the paper counts.

PROPOSALS = """\
- absorb_into: salt expulsion
  absorb: [cluster size dependence of retention]
  reason: same thing
  evidence: [Fennimore 2001]
  confidence: high
- absorb_into: mean field theory
  absorb: [gradient lattice salt model]
  reason: same thing
  evidence: [Fennimore 2001]
  confidence: medium
"""


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def test_apply_and_review_keep_the_session_survivor(tmp_path: Path):
    cfg, z, skill = library(tmp_path)
    out = io.StringIO()
    code = run_consolidate(cfg, extractor=FakeConsolidate(PROPOSALS), out=out, skill_dir=skill)
    text = out.getvalue()
    assert code == 0
    merges = read_entries(cfg.merges_path)
    assert [(e["absorb_into"], e["absorb"]) for e in merges] == [
        ("salt expulsion", ["cluster size dependence of retention"])]
    pending = read_entries(review_path(cfg))
    assert [(e["absorb_into"], e["absorb"]) for e in pending] == [("mean field theory", ["gradient lattice salt model"])]
    # The run reports the survivor it applied and the one it left for review, never a line per session.
    assert "Applied to concepts_merges.yaml: 1" in text and "Pending in merges_review.yaml: 1" in text
    assert "session:" not in text
