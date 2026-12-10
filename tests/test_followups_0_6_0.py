"""Identity follow-ups (hub links to papers, canonical spelling, corpus rule) and skill 0.6.0 rendering."""

import json
import shutil
from pathlib import Path

import pytest

from zotwise.render.concepts import ConceptIndex, build_entries
from zotwise.render.corpus import corpus_paths, newest_per_key
from zotwise.render.errors import RenderError
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, pass_b, render_one
from zotwise.render.paths import HUB_SPARSE_DIR, PAPER_DIR

from conftest import zotero_item

FIXTURE = Path(__file__).parent / "fixtures" / "hand_made_0.6.0" / "TEST0103.json"


def _rec(author: str, year: int, version: str = "0.5.2", **concepts) -> dict:
    return {"source": {"path": "x.pdf", "skill_version": version, "pages": 1},
            "bib": {"title": f"{author} paper", "authors": [author], "year": year},
            "study_type": "experimental", "core_finding": f"{author} found.", "concepts": concepts}


def _snap(**added: str) -> dict:
    return {key: zotero_item(key, f"{key} title", [("A", key.title())], 2000, date_added=when)
            for key, when in added.items()}


# Canonical spelling of a concept.

def test_canonical_is_spelling_with_most_papers():
    records = [("K1", _rec("a", 1, topics=["cytochrome C"])),
               ("K2", _rec("b", 1, topics=["cytochrome c"])),
               ("K3", _rec("c", 1, topics=["cytochrome c"]))]
    assert build_entries(records)["cytochrome c"].canonical == "cytochrome c"


def test_tie_goes_to_earliest_added_paper(tmp_path):
    corpus = tmp_path / "c"
    corpus.mkdir()
    (corpus / "AAAA.json").write_text(json.dumps(_rec("a", 1, topics=["cytochrome c"])))
    (corpus / "ZZZZ.json").write_text(json.dumps(_rec("z", 1, topics=["cytochrome C"])))
    # ZZZZ was added first, so its spelling wins the 1-1 tie and it is first_seen, despite key order.
    snap = _snap(AAAA="2024-05-01T00:00:00Z", ZZZZ="2023-01-01T00:00:00Z")
    pass_a(corpus, tmp_path / "i", None, snap)
    (entry,) = _load_yaml(tmp_path / "i" / INDEX_NAME)
    assert entry["canonical"] == "cytochrome C" and entry["first_seen"] == "ZZZZ"
    assert entry["aliases"] == ["cytochrome c"]


def test_tie_goes_to_singular_before_earliest_paper():
    # The plural paper comes first in paper order, yet the 1-1 tie goes to the singular.
    records = [("K1", _rec("a", 1, topics=["electrostatic interactions"])),
               ("K2", _rec("b", 1, topics=["electrostatic interaction"]))]
    assert build_entries(records)["electrostatic interaction"].canonical == "electrostatic interaction"


def test_clear_plural_majority_still_wins():
    records = [("K1", _rec("a", 1, materials=["gold nanoparticles"])),
               ("K2", _rec("b", 1, materials=["gold nanoparticle"])),
               ("K3", _rec("c", 1, materials=["gold nanoparticles"]))]
    assert build_entries(records)["gold nanoparticle"].canonical == "gold nanoparticles"


def test_paper_not_in_snapshot_sorts_after_dated_papers(tmp_path):
    corpus = tmp_path / "c"
    corpus.mkdir()
    (corpus / "AAAA.json").write_text(json.dumps(_rec("a", 1, topics=["water"])))
    (corpus / "ZZZZ.json").write_text(json.dumps(_rec("z", 1, topics=["Water"])))
    pass_a(corpus, tmp_path / "i", None, _snap(ZZZZ="2024-01-01T00:00:00Z"))
    (entry,) = _load_yaml(tmp_path / "i" / INDEX_NAME)
    assert entry["canonical"] == "Water" and entry["first_seen"] == "ZZZZ"


def test_merge_absorb_into_still_overrides(tmp_path):
    corpus = tmp_path / "c"
    corpus.mkdir()
    for key in ("K1", "K2"):
        (corpus / f"{key}.json").write_text(json.dumps(_rec(key, 1, topics=["mixed-mode chromatography"])))
    merges = tmp_path / "m.yaml"
    merges.write_text("- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n")
    pass_a(corpus, tmp_path / "i", merges, {})
    assert [e["canonical"] for e in _load_yaml(tmp_path / "i" / INDEX_NAME)] == ["multimodal chromatography"]


# Corpus: the newest JSON per item key.

def test_newest_json_per_key_across_versions(tmp_path):
    out = tmp_path / "out"
    for version, keys in {"0.5.2": ["K1", "K2"], "0.6.0": ["K2", "K3"], "0.10.0": ["K3"]}.items():
        (out / version).mkdir(parents=True)
        for key in keys:
            (out / version / f"{key}.json").write_text("{}")
    for junk in ("_superseded", "_invalid"):
        (out / "0.10.0" / junk).mkdir()
        (out / "0.10.0" / junk / "K1.json").write_text("{}")
    (out / "notes").mkdir()
    (out / "notes" / "K1.json").write_text("{}")
    got = {p.stem: p.parent.name for p in newest_per_key(out)}
    assert got == {"K1": "0.5.2", "K2": "0.6.0", "K3": "0.10.0"}
    assert [p.parent.name for p in corpus_paths(out / "0.5.2")] == ["0.5.2", "0.5.2"]


def test_mixed_version_corpus_renders_each_from_its_newest(tmp_path):
    out, index, vault = tmp_path / "out", tmp_path / "index", tmp_path / "vault"
    (out / "0.5.2").mkdir(parents=True)
    (out / "0.6.0").mkdir()
    (out / "0.5.2" / "OLDKEY01.json").write_text(json.dumps(_rec("Old", 2001, topics=["water"])))
    (out / "0.5.2" / "TEST0103.json").write_text(json.dumps(_rec("Stale", 2003, topics=["stale concept"])))
    shutil.copy(FIXTURE, out / "0.6.0" / "TEST0103.json")
    pass_a(out, index, None, {})
    names = [e["canonical"] for e in _load_yaml(index / INDEX_NAME)]
    assert "stale concept" not in names and "salt expulsion" in names and "water" in names
    assert pass_b(out, vault, index, {}) == 0
    notes = sorted(p.name for p in (vault / PAPER_DIR).glob("*.md"))
    assert notes == ["Old - 2001.md", "Quillfeather et al. - 2003.md"]


# Hub label and Year column, Zotero first.

def test_hub_label_and_year_from_zotero(tmp_path):
    corpus, index, vault = tmp_path / "c", tmp_path / "i", tmp_path / "v"
    corpus.mkdir()
    (corpus / "TEST0104.json").write_text(json.dumps(_rec("S Wexcombe", 2016, topics=["water"])))
    snap = {"TEST0104": zotero_item("TEST0104", "T", [("S.", "Wexcombe")], 2017)}
    pass_a(corpus, index, None, snap)
    pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index), snap)
    hub = (vault / HUB_SPARSE_DIR / "water.md").read_text()
    assert "[[Literature/Extractions/Wexcombe - 2017\\|Wexcombe 2017]] | 2017 |" in hub
    assert "year_first: 2017" in hub


# Skill 0.6.0 rendering.

def _render_fixture(tmp_path: Path, key: str = "TEST0103") -> str:
    corpus, index, vault = tmp_path / "c", tmp_path / "i", tmp_path / "v"
    corpus.mkdir()
    shutil.copy(FIXTURE, corpus / f"{key}.json")
    pass_a(corpus, index, None, {})
    note = vault / PAPER_DIR / "n.md"
    note.parent.mkdir(parents=True)
    render_one(corpus / f"{key}.json", note, ConceptIndex(_load_yaml(index / INDEX_NAME)), {})
    return note.read_text()


def test_0_6_0_concepts_section_lists_used_as(tmp_path):
    text = _render_fixture(tmp_path)
    assert ("**Materials**\n- [[Literature/Connections/Concepts/Sparse/phenyl agarose resin|phenyl agarose resin]]: "
            "resin whose ligand clusters set the salt field\n\n**Targets**\n") in text
    assert "**Methods:**" not in text


def test_0_6_0_frontmatter_pdf_sha256_and_absent_quality_fields(tmp_path):
    text = _render_fixture(tmp_path)
    assert "pdf_sha256: fc17aadfef7d91761206f973586d5025ddc29e6a1e9a9b427a89250ebbb57bf4\n" in text
    assert "legibility" not in text


def test_0_6_0_exhibits_render_end_to_end(tmp_path):
    """TF-9: the fixture carries exhibits as 0.6.0 records do; figures in number order, then tables."""
    text = _render_fixture(tmp_path)
    figures = text.index("> [!abstract]- Figures (2)")
    tables = text.index("> [!abstract]- Tables (1)")
    one = text.index("> | 1 | Pore geometry and protein placement |  | p. 2, Methods |")
    two = text.index("> | 2 | Salt concentration profile near the resin surface against distance (nm) | Salt is depleted")
    assert figures < one < two < tables and "n_exhibits: 3\n" in text


def test_0_6_0_item_key_disagreement_is_hard_error(tmp_path):
    with pytest.raises(RenderError, match="disagrees"):
        _render_fixture(tmp_path, key="OTHERKEY")


def test_0_6_0_string_concepts_are_a_shape_error(tmp_path):
    record = json.loads(FIXTURE.read_text())
    record["concepts"]["topics"] = ["salt mediated adsorption"]
    path = tmp_path / "TEST0103.json"
    path.write_text(json.dumps(record))
    pass_a(tmp_path, tmp_path / "i", None, {})
    with pytest.raises(RenderError, match="name, used_as"):
        render_one(path, tmp_path / "n.md", ConceptIndex(_load_yaml(tmp_path / "i" / INDEX_NAME)), {})


def test_pre_0_6_0_concepts_keep_one_line_per_bucket(tmp_path):
    record = _rec("Old", 2001, methods=["ITC", "NMR"])
    path = tmp_path / "OLDKEY01.json"
    path.write_text(json.dumps(record))
    pass_a(tmp_path, tmp_path / "i", None, {})
    render_one(path, tmp_path / "n.md", ConceptIndex(_load_yaml(tmp_path / "i" / INDEX_NAME)), {})
    assert "**Methods:** [[Literature/Connections/Concepts/Sparse/ITC|ITC]], [[" in (tmp_path / "n.md").read_text()


def test_hub_used_as_column_mixed_versions(tmp_path):
    corpus, index, vault = tmp_path / "c", tmp_path / "i", tmp_path / "v"
    corpus.mkdir()
    record = json.loads(FIXTURE.read_text())
    # Same concept in two buckets with two phrases: both, joined by "; ".
    record["concepts"]["methods"].append({"name": "phenyl agarose resin", "used_as": "reference | fluid"})
    (corpus / "TEST0103.json").write_text(json.dumps(record))
    (corpus / "OLDKEY01.json").write_text(json.dumps(_rec("Old", 2001, topics=["phenyl agarose resin", "ITC"])))
    pass_a(corpus, index, None, {})
    pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index), {})
    hub = (vault / HUB_SPARSE_DIR / "phenyl agarose resin.md").read_text()
    assert "| Paper | Year | Study type | Used as | Core finding | Tagged as |" in hub
    assert "| reference \\| fluid; resin whose ligand clusters set the salt field |" in hub
    old_row = next(line for line in hub.splitlines() if "Old 2001" in line)
    assert old_row.split(" | ")[3] == ""                          # pre-0.6.0 row: empty Used as
    itc = (vault / HUB_SPARSE_DIR / "ITC.md").read_text()
    assert "| Paper | Year | Study type | Core finding | Tagged as |" in itc   # no 0.6.0 paper: five columns
