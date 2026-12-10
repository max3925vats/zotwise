"""Sparse hubs: concepts below summary_min_papers have their hubs in the sparse
folder, hubs move when their concept crosses the threshold, and both folders are one hub set."""

import json
from pathlib import Path, PurePosixPath

import pytest

from zotwise.config import ConfigError, load_config
from zotwise.render.concepts import ConceptIndex, concept_link
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.paths import HUB_DIR, HUB_SPARSE_DIR, LayoutError, check_layout

NOTES = "## Notes\nMy synthesis, hand written.\n"


def _rec(*topics: str) -> dict:
    return {"bib": {"authors": ["A Author"], "year": 2001}, "study_type": "experimental",
            "core_finding": "Found.", "concepts": {"topics": list(topics)}}


class Hubs:
    def __init__(self, root: Path) -> None:
        self.corpus, self.index, self.vault = root / "corpus", root / "index", root / "vault"
        self.corpus.mkdir()
        self.vault.mkdir()
        self.main, self.sparse = self.vault / HUB_DIR, self.vault / HUB_SPARSE_DIR

    def run(self, records: dict, **kw):
        for path in self.corpus.glob("*.json"):
            path.unlink()
        for key, record in records.items():
            (self.corpus / f"{key}.json").write_text(json.dumps(record))
        pass_a(self.corpus, self.index)
        return pass_c(self.corpus, self.vault, _load_yaml(self.index / INDEX_NAME), load_notenames(self.index), **kw)

    def files(self) -> list:
        return sorted(p.relative_to(self.main).as_posix() for p in self.main.rglob("*.md"))


def _papers(n: int, *topics: str) -> dict:
    return {f"P{i}": _rec(*topics) for i in range(1, n + 1)}


def _persist(text: str) -> str:
    return text[text.index("<!-- PERSIST:BEGIN -->"):]


def test_a_concept_crossing_up_and_down_moves_its_hub(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run(_papers(2, "water"))
    assert hubs.files() == ["Sparse/water.md"]
    report = hubs.run(_papers(3, "water"))
    assert report.moved == ["Literature/Connections/Concepts/Sparse/water.md -> Literature/Connections/Concepts/water.md"]
    assert report.renamed == [] and report.shadowed == [] and report.failed == []
    assert hubs.files() == ["water.md"]
    report = hubs.run(_papers(2, "water"))
    assert len(report.moved) == 1 and report.deleted == [] and report.parked == []
    assert hubs.files() == ["Sparse/water.md"]
    # A render with nothing crossing moves nothing.
    assert hubs.run(_papers(2, "water")).moved == []


def test_hand_written_notes_survive_a_move(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run(_papers(2, "water"))
    path = hubs.sparse / "water.md"
    text = path.read_text().replace("## Notes\n", NOTES)
    path.write_text(text)
    hubs.run(_papers(4, "water"))
    moved = (hubs.main / "water.md").read_text()
    assert _persist(moved) == _persist(text) and "papers: 4" in moved and not path.exists()


def test_a_move_and_a_spelling_change_are_one_move(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run(_papers(2, "protein a"))
    (hubs.sparse / "protein a.md").write_text((hubs.sparse / "protein a.md").read_text().replace("## Notes\n", NOTES))
    records = {**_papers(2, "protein a"), "P3": _rec("Protein A"), "P4": _rec("Protein A"), "P5": _rec("Protein A")}
    report = hubs.run(records)
    assert report.moved == ["Literature/Connections/Concepts/Sparse/protein a.md -> "
                            "Literature/Connections/Concepts/Protein A.md"]
    assert report.renamed == [] and report.parked == [] and report.deleted == []
    assert hubs.files() == ["Protein A.md"] and NOTES in (hubs.main / "Protein A.md").read_text()


def test_dry_run_counts_moves_and_moves_nothing(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run(_papers(2, "water", "ice"))
    report = hubs.run(_papers(3, "water", "ice"), dry_run=True)
    assert len(report.moved) == 2 and hubs.files() == ["Sparse/ice.md", "Sparse/water.md"]
    assert len(hubs.run(_papers(3, "water", "ice")).moved) == 2 and hubs.files() == ["ice.md", "water.md"]


def test_an_orphan_in_the_sparse_folder_is_deleted_or_parked_in_the_one_orphaned_folder(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.run({"P1": _rec("water", "ice", "salt")})
    salt = hubs.sparse / "salt.md"
    salt.write_text(salt.read_text().replace("## Notes\n", NOTES))
    report = hubs.run({"P1": _rec("water")})
    assert report.deleted == ["ice.md"] and report.parked == ["salt.md"]
    assert hubs.files() == ["Sparse/water.md", "_orphaned/salt.md"]
    assert not (hubs.sparse / "_orphaned").exists()


def test_a_foreign_file_in_the_sparse_folder_is_left_alone(tmp_path):
    hubs = Hubs(tmp_path)
    hubs.sparse.mkdir(parents=True)
    (hubs.sparse / "mine.md").write_text("my own note\n")
    report = hubs.run({"P1": _rec("water")})
    assert report.foreign == ["mine.md"] and report.failed == []
    assert (hubs.sparse / "mine.md").read_text() == "my own note\n"


def test_filenames_are_unique_across_both_folders(tmp_path):
    # A hand-made note in the main folder holds the name of a sparse concept's hub: the hub fails, the
    # note is left alone (both folders are one hub set).
    hubs = Hubs(tmp_path)
    hubs.main.mkdir(parents=True)
    (hubs.main / "water.md").write_text("my own note\n")
    report = hubs.run({"P1": _rec("water")})
    assert report.failed == ["water"] and not (hubs.sparse / "water.md").exists()
    assert (hubs.main / "water.md").read_text() == "my own note\n"


def test_one_path_function_for_links_and_files():
    layout = check_layout("Literature/Extractions", str(HUB_DIR), "Concepts")
    index = ConceptIndex([{"canonical": "water", "papers": 2}, {"canonical": "ice", "papers": 3}], layout)
    assert index.hub_path("water") == HUB_SPARSE_DIR / "water.md"
    assert index.hub_path("ice") == HUB_DIR / "ice.md"
    assert concept_link(index, "water", "Water") == f"[[{HUB_SPARSE_DIR}/water|Water]]"
    assert concept_link(index, "ice", "ice") == f"[[{HUB_DIR}/ice|ice]]"
    # The threshold follows summary_min_papers.
    assert ConceptIndex([{"canonical": "water", "papers": 2}],
                        check_layout("P", "H", "B", None, 2)).hub_path("water") == PurePosixPath("H/water.md")


@pytest.mark.parametrize("sparse, why", [
    ("/abs/Sparse", "relative"),
    ("Literature/../Sparse", "'..'"),
    ("Elsewhere/Sparse", "inside hub_dir"),
    ("Literature/Connections/Concepts", "differ"),
    ("Literature/Connections/Concepts/_orphaned", "_orphaned"),
    ("Literature/Connections/Concepts/_orphaned/x", "_orphaned"),
    ("Literature/Connections", "inside hub_dir"),
])
def test_guards_refuse(sparse, why):
    with pytest.raises(LayoutError, match=why):
        check_layout("Literature/Extractions", "Literature/Connections/Concepts", "Concepts", sparse)


def test_guards_refuse_the_paper_and_briefing_folders():
    # Beside the hub folder is allowed, but not when that is the paper or briefing folder.
    with pytest.raises(LayoutError, match="paper_dir"):
        check_layout("Literature/Extractions", "Literature/Hubs", "Concepts", "Literature/Extractions")
    with pytest.raises(LayoutError, match="briefing_concepts_dir"):
        check_layout("Papers", "Hubs", "Briefing", "Briefing")
    with pytest.raises(LayoutError, match="briefing_concepts_dir"):
        check_layout("Papers", "Briefing/Hubs", "Briefing", "Briefing/Sparse")


def test_inside_or_beside_is_accepted_and_unset_follows_hub_dir():
    assert check_layout("P", "Lit/Concepts", "B", "Lit/Concepts/Rare").sparse_dir == PurePosixPath("Lit/Concepts/Rare")
    assert check_layout("P", "Lit/Concepts", "B", "Lit/Sparse concepts").sparse_dir == PurePosixPath("Lit/Sparse concepts")
    assert check_layout("P", "Lit/Concepts", "B").sparse_dir == PurePosixPath("Lit/Concepts/Sparse")


def _config(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "v"\ndata_dir = "d"\n{extra}')
    return path


def test_config_key_and_its_guard(tmp_path):
    cfg = load_config(_config(tmp_path, 'hub_sparse_dir = "Literature/Connections/Rare"\nsummary_min_papers = 4\n'))
    assert cfg.layout.sparse_dir == PurePosixPath("Literature/Connections/Rare") and cfg.layout.sparse_below == 4
    assert load_config(_config(tmp_path, "")).layout.sparse_dir == HUB_SPARSE_DIR
    with pytest.raises(ConfigError, match="hub_sparse_dir"):
        load_config(_config(tmp_path, 'hub_sparse_dir = "Concepts/Sparse"\n'))
    with pytest.raises(ConfigError, match="answers_dir"):
        load_config(_config(tmp_path, 'hub_sparse_dir = "Literature/Connections/Rare"\n'
                                      'answers_dir = "Literature/Connections/Rare/Answers"\n'))
