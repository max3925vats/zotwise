"""Hub identity by concept key."""

import json
import logging
from pathlib import Path

import pytest

from zotwise.render.concepts import ConceptIndex, build_entries, normalize
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.paths import HUB_DIR

from conftest import FLAT

PERSIST_TEXT = "## Notes\nMy synthesis of binding sites.\n\n- a list item\n"
SINGULAR, PLURAL = "protein-ligand binding site", "protein–ligand binding sites"


def _rec(*topics: str) -> dict:
    return {"bib": {"authors": ["A Author"], "year": 2001}, "study_type": "experimental",
            "core_finding": "Found.", "concepts": {"topics": list(topics)}}


def _render(tmp_path: Path, records: dict, merges: str = ""):
    corpus, index_dir, vault = tmp_path / "corpus", tmp_path / "index", tmp_path / "vault"
    corpus.mkdir(exist_ok=True)
    vault.mkdir(exist_ok=True)
    for path in corpus.glob("*.json"):
        path.unlink()
    for key, record in records.items():
        (corpus / f"{key}.json").write_text(json.dumps(record))
    merges_path = tmp_path / "merges.yaml"
    merges_path.write_text(merges)
    pass_a(corpus, index_dir, merges_path)
    entries = _load_yaml(index_dir / INDEX_NAME)
    return pass_c(corpus, vault, entries, load_notenames(index_dir), layout=FLAT), vault / HUB_DIR


def _persist(text: str) -> str:
    return text[text.index("<!-- PERSIST:BEGIN -->"):]


@pytest.mark.parametrize("dash", ["-", "‐", "‑", "‒", "–", "−", "﹣", "－"])
def test_dash_variants_normalize_as_hyphens(dash):
    assert normalize(f"protein{dash}ligand binding site") == "protein ligand binding site"


def test_en_dash_plural_and_hyphen_singular_reach_one_entry_today():
    entries = build_entries([("P1", _rec(SINGULAR)), ("P2", _rec(PLURAL))])
    assert len(entries) == 1
    (entry,) = entries.values()
    assert entry.key == "protein ligand binding site" and sorted(entry.raws) == sorted([SINGULAR, PLURAL])


def test_concept_key_in_frontmatter_after_canonical(tmp_path):
    _, hubs = _render(tmp_path, {"P1": _rec(SINGULAR), "P2": _rec(PLURAL)})
    text = (hubs / f"{SINGULAR}.md").read_text()
    assert f"canonical: {SINGULAR}\nconcept_key: protein ligand binding site\nslug:" in text


def test_spelling_change_renames_hub_in_place_keeping_persist_zone(tmp_path):
    report, hubs = _render(tmp_path, {"P1": _rec(SINGULAR), "P2": _rec(PLURAL)})
    hub = hubs / f"{SINGULAR}.md"
    text = hub.read_text().replace("## Notes\n", PERSIST_TEXT, 1).replace("---\n\n<!--", "rating: 5\n---\n\n<!--", 1)
    hub.write_text(text)
    # A third paper writes the en dash plural: it now has the most papers and becomes canonical.
    report, hubs = _render(tmp_path, {"P1": _rec(SINGULAR), "P2": _rec(PLURAL), "P3": _rec(PLURAL)})
    assert report.renamed == [f"{SINGULAR}.md -> {PLURAL}.md"]
    assert report.parked == [] and report.deleted == [] and report.failed == []
    assert sorted(p.name for p in hubs.glob("*.md")) == [f"{PLURAL}.md"]
    after = (hubs / f"{PLURAL}.md").read_text()
    assert _persist(after) == _persist(text)
    assert "\nrating: 5\n" in after and f"canonical: {PLURAL}\nconcept_key: protein ligand binding site\n" in after


def test_legacy_hub_without_concept_key_found_by_filename_and_given_the_key(tmp_path):
    _, hubs = _render(tmp_path, {"P1": _rec("hydrophobicity")})
    hub = hubs / "hydrophobicity.md"
    legacy = hub.read_text().replace("concept_key: hydrophobicity\n", "").replace("## Notes\n", PERSIST_TEXT, 1)
    hub.write_text(legacy)
    report, _ = _render(tmp_path, {"P1": _rec("hydrophobicity")})
    assert report.written == ["hydrophobicity"] and report.parked == [] and report.deleted == []
    after = hub.read_text()
    assert "concept_key: hydrophobicity\n" in after and _persist(after) == _persist(legacy)


def test_hub_with_key_wins_over_a_stale_filename_match(tmp_path):
    """A keyed hub whose key is no longer live is an orphan even if a live entry has its filename's spelling."""
    _, hubs = _render(tmp_path, {"P1": _rec("hydrophobicity")})
    hub = hubs / "hydrophobicity.md"
    hub.write_text(hub.read_text().replace("concept_key: hydrophobicity", "concept_key: something else")
                   .replace("## Notes\n", PERSIST_TEXT, 1))
    report, _ = _render(tmp_path, {"P1": _rec("hydrophobicity")})
    assert report.parked == ["hydrophobicity.md"]
    assert (hubs / "_orphaned" / "hydrophobicity.md").exists() and (hubs / "hydrophobicity.md").exists()


def test_absorb_still_parks_a_touched_hub(tmp_path, caplog):
    records = {"P1": _rec("mixed-mode chromatography"), "P2": _rec("multimodal chromatography")}
    _, hubs = _render(tmp_path, records)
    hub = hubs / "mixed-mode chromatography.md"
    touched = hub.read_text().replace("## Notes\n", PERSIST_TEXT, 1)
    hub.write_text(touched)
    merges = "- absorb_into: multimodal chromatography\n  absorb: [mixed-mode chromatography]\n"
    with caplog.at_level(logging.WARNING):
        report, _ = _render(tmp_path, records, merges)
    assert report.parked == ["mixed-mode chromatography.md"] and report.renamed == []
    assert (hubs / "_orphaned" / "mixed-mode chromatography.md").read_text() == touched
    assert "now an alias of 'multimodal chromatography'" in caplog.text


def test_concept_key_of_a_plural_canonical_is_the_singular():
    index = ConceptIndex([{"canonical": PLURAL, "aliases": [SINGULAR]}, {"canonical": "kinetics", "aliases": []}])
    assert index.concept_key(PLURAL) == "protein ligand binding site"
    assert index.concept_key("kinetics") == "kinetics"   # never blind-singularized
