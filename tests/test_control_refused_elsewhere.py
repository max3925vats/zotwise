"""How the status counts papers per extraction model, and papers one model refused and another extracted: from a real
state database and JSONs in temp folders."""

from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import pytest

from zotwise.config import Config
from zotwise.control import status
from zotwise.control.text import status_lines
from zotwise.ingest import state as st
from zotwise.ingest.skill import skill_version

NOW, BEFORE, OLDER = "claude-opus-5-6", "claude-opus-5-5", "claude-opus-5"
FALLBACK = ((BEFORE, "high"), (OLDER, "high"))


def _corpus(tmp_path: Path, papers: Dict[str, Tuple[Sequence[str], Optional[str]]],
            fallback: Any = FALLBACK, json_gone: Sequence[str] = ()) -> Config:
    """A library where each key was refused by the first models named and extracted on the last (None: not at all)."""
    data = tmp_path / "data"
    data.mkdir()
    (tmp_path / "vault").mkdir()
    cfg = Config(vault_root=tmp_path / "vault", data_dir=data, model=NOW, extract_refusal_models=fallback)
    version = skill_version()
    folder = cfg.out_dir / version
    folder.mkdir(parents=True)
    conn = st.connect(data / "state.sqlite")
    for key, (refused, extracted) in papers.items():
        for model in refused:
            st.record_refusal(conn, key, version, model, "safety check")
        if extracted is None:
            continue
        st.record_extraction(conn, {
            "run_id": "r", "item_key": key, "skill_version": version, "json_path": f"out/{version}/{key}.json",
            "model_requested": extracted, "effort": "high", "models_served": [extracted], "model_mismatch": 0,
            "sha256_zotero": None, "sha256_read": None, "extracted_at": "2026-12-01T00:00:00Z", "outcome": "ok",
            "reason": None})
        if key not in json_gone:
            (folder / f"{key}.json").write_text("{}")
    conn.close()
    return cfg


CASES = [
    ((), BEFORE, 0),
    ((BEFORE,), BEFORE, 0),
    ((BEFORE,), OLDER, 1),
    ((NOW,), BEFORE, 1),
    ((NOW, BEFORE), OLDER, 1),
    ((BEFORE,), NOW, 0),
    ((BEFORE,), None, 0),
]


@pytest.mark.parametrize("fallback", [FALLBACK, ()], ids=["with a fallback list", "with an empty list"])
@pytest.mark.parametrize("refused, extracted, count", CASES)
def test_a_paper_counts_when_another_model_than_the_one_that_refused_it_extracted_it(
        tmp_path: Path, refused: Sequence[str], extracted: Optional[str], count: int, fallback: Any) -> None:
    p = status.corpus(_corpus(tmp_path, {"AAAA0001": (refused, extracted)}, fallback))["papers"]
    assert p["refused_then_extracted_elsewhere"] == count


def test_papers_are_counted_per_model_most_first_and_the_older_count_keeps_its_meaning(tmp_path: Path) -> None:
    cfg = _corpus(tmp_path, {"AAAA0001": ((), OLDER), "AAAA0002": ((), BEFORE), "AAAA0003": ((), BEFORE),
                             "AAAA0004": ((), NOW), "AAAA0005": ((BEFORE,), None), "AAAA0006": ((), BEFORE)})
    p = status.corpus(cfg)["papers"]
    assert list(p["extracted_by_model"].items()) == [(BEFORE, 3), (OLDER, 1), (NOW, 1)]
    assert p["extracted_with_other_model"] == 4 and p["refused_then_extracted_elsewhere"] == 0


def test_a_paper_whose_json_is_gone_is_not_extracted_on_any_model(tmp_path: Path) -> None:
    cfg = _corpus(tmp_path, {"AAAA0001": ((BEFORE,), OLDER)}, json_gone=["AAAA0001"])
    p = status.corpus(cfg)["papers"]
    assert p["extracted_by_model"] == {} and p["refused_then_extracted_elsewhere"] == 0
    assert p["refused_waiting"] == 1


def test_no_state_database_gives_empty_counts(tmp_path: Path) -> None:
    (tmp_path / "vault").mkdir()
    p = status.corpus(Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data", model=NOW))["papers"]
    assert p["extracted_by_model"] == {} and p["refused_then_extracted_elsewhere"] == 0


def test_the_terminal_status_prints_the_papers_per_model(tmp_path: Path) -> None:
    papers = {f"AAAA{i:04d}": ((), BEFORE) for i in range(3)}
    cfg = _corpus(tmp_path, {**papers, "BBBB0001": ((BEFORE,), OLDER)})
    text = "\n".join(status_lines(status.snapshot(cfg, ["corpus"])))
    assert (f"extracted per model: {BEFORE} 3, {OLDER} 1 (configured {NOW}); "
            f"refusal fallback {BEFORE}, {OLDER}") in text
    assert "other than the configured" not in text
