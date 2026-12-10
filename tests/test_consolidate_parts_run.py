"""`zotwise consolidate` with a fake 0.2.0 session that
writes part files. Parts taken in order up to the first missing or unparseable one, applied on ok and after a
stop on the model asked for, the last run advancing on ok and on a refusal. No test runs claude."""

import io
import json
from pathlib import Path
from typing import List

import pytest

from zotwise.consolidate import inputs as inputs_mod
from zotwise.consolidate.inputs import PARTS, build_inputs, read_parts_table
from zotwise.consolidate.run import last_run, run_consolidate
from zotwise.consolidate.store import read_entries, review_path
from zotwise.ingest import extract as extract_mod

from consolidate_fakes import FakeConsolidate, library

ABSORB = """\
- absorb_into: cluster size dependence of retention
  absorb: [salt expulsion]
  reason: same thing
  evidence: [Fennimore 2001]
  confidence: high
"""
BROADER = """\
- broader: salt mediated adsorption
  narrower: [pore salt depletion]
  reason: kinds of it
  evidence: [Fennimore 2001]
  confidence: medium
"""
RELATE = """\
- relate: [mean field theory, gradient lattice salt model]
  reason: alike, distinct
  evidence: [Fennimore 2001]
  confidence: low
"""


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    # Small parts, so the fifteen-concept fixture vocabulary makes several.
    monkeypatch.setattr(inputs_mod, "VOCABULARY_PER_PART", 3)
    cfg, z, skill = library(tmp_path)
    build_inputs(cfg, tmp_path / "probe", None)
    names = read_parts_table(tmp_path / "probe" / PARTS)
    assert len(names) >= 5
    return cfg, skill, names


def _run(cfg, skill, fake):
    out = io.StringIO()
    code = run_consolidate(cfg, extractor=fake, out=out, skill_dir=skill, verbose=True)
    return code, out.getvalue()


def _parts(names: List[str], *texts: str):
    return list(zip(names, texts))


def _log_line(cfg):
    lines = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    return [x for x in lines if x["type"] == "consolidate"][-1]


def test_all_parts_ok_are_applied_as_one_file(env):
    cfg, skill, names = env
    texts = [ABSORB, BROADER, RELATE] + ["[]\n"] * (len(names) - 3)
    code, text = _run(cfg, skill, FakeConsolidate(parts=_parts(names, *texts)))
    n = len(names)
    assert code == 0 and f"Parts: {n} of {n} written; parts {n} of {n} applied\n" in text
    assert "Parts not applied" not in text
    assert len(read_entries(cfg.merges_path)) == 1 and len(read_entries(review_path(cfg))) == 2
    assert last_run(cfg) is not None
    line = _log_line(cfg)
    assert line["parts_total"] == n and line["parts_applied"] == names and line["parts_not_applied"] == []
    kept = next((cfg.data_dir / "logs" / "consolidate").glob("*.proposals.yaml")).read_text()
    assert kept.startswith("# consolidate run ") and f"# {names[0]}\n- absorb_into:" in kept
    assert f"# {names[3]}\n[]\n" in kept


def test_a_refusal_after_three_parts_applies_them_and_advances_the_last_run(env):
    cfg, skill, names = env
    fake = FakeConsolidate(mode="refused", parts=_parts(names, ABSORB, BROADER, RELATE))
    code, text = _run(cfg, skill, fake)
    assert code == 1 and f"parts 3 of {len(names)} applied; part 4 refused" in text
    assert "Parts not applied: " + ", ".join(names[3:]) in text
    assert len(read_entries(cfg.merges_path)) == 1 and len(read_entries(review_path(cfg))) == 2
    assert last_run(cfg) is not None
    assert _log_line(cfg)["parts_not_applied"] == names[3:]


def test_a_usage_limit_after_two_parts_applies_them_and_does_not_advance(env):
    cfg, skill, names = env
    code, text = _run(cfg, skill, FakeConsolidate(mode="limit", parts=_parts(names, ABSORB, BROADER)))
    assert code == 2 and f"parts 2 of {len(names)} applied; part 3 usage limit" in text
    assert len(read_entries(cfg.merges_path)) == 1 and len(read_entries(review_path(cfg))) == 1
    assert last_run(cfg) is None


def test_a_missing_part_ends_the_list_though_a_later_one_is_there(env):
    cfg, skill, names = env
    fake = FakeConsolidate(parts=[(names[0], ABSORB), (names[2], RELATE)])
    code, text = _run(cfg, skill, fake)
    assert code == 0 and f"parts 1 of {len(names)} applied; part 2 missing" in text
    assert len(read_entries(cfg.merges_path)) == 1 and not review_path(cfg).exists()
    assert _log_line(cfg)["parts_written"] == [names[0], names[2]]


def test_an_unparseable_part_stops_there(env):
    cfg, skill, names = env
    fake = FakeConsolidate(parts=_parts(names, ABSORB, "- absorb_into: [unclosed\n", RELATE))
    code, text = _run(cfg, skill, fake)
    assert code == 0 and f"parts 1 of {len(names)} applied; part 2 {names[1]} does not parse" in text
    assert len(read_entries(cfg.merges_path)) == 1 and not review_path(cfg).exists()


def test_an_unparseable_first_part_fails_the_run_and_applies_nothing(env):
    cfg, skill, names = env
    code, text = _run(cfg, skill, FakeConsolidate(parts=_parts(names, "- [unclosed\n", ABSORB)))
    assert code == 1 and "nothing applied" in text and not cfg.merges_path.exists() and last_run(cfg) is None


def test_a_later_part_naming_an_absorbed_name_resolves_to_the_survivor(env):
    cfg, skill, names = env
    later = BROADER.replace("[pore salt depletion]", "[salt expulsion]").replace("medium", "high")
    code, text = _run(cfg, skill, FakeConsolidate(parts=_parts(names, ABSORB, later)))
    assert code == 0 and "Dropped: 0" in text
    kept = read_entries(cfg.merges_path)
    assert len(kept) == 2 and kept[1]["narrower"] == ["salt expulsion"]


def test_a_served_model_mismatch_applies_no_part(env):
    cfg, skill, names = env
    code, text = _run(cfg, skill, FakeConsolidate(mode="mismatch", parts=_parts(names, ABSORB, BROADER)))
    assert code == 1 and "served by claude-sonnet-5-5" in text
    assert not cfg.merges_path.exists() and not review_path(cfg).exists() and last_run(cfg) is None
