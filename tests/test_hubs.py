"""Pass C concept hubs and the pass B changes that ship with them (frontmatter, the Concepts section)."""

import json
import logging
import os
from pathlib import Path, PurePosixPath

import pytest

from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a
from zotwise.render.concepts import ConceptIndex, render_concepts
from zotwise.render.errors import RenderError
from zotwise.render.frontmatter import machine_keys, merge
from zotwise.render.zotero_meta import paper_view
from zotwise.render.hub_render import cut_core_finding
from zotwise.render.hubs import pass_c
from zotwise.render.paths import HUB_DIR, VaultLayout, check_paths

from conftest import FLAT

# A paper absent from the snapshot: JSON alone, in_zotero false.
_VIEW = paper_view("KEY00001", {}, {})


def _rec(author: str, year, core, study="experimental", **concepts) -> dict:
    return {"bib": {"authors": [author], "year": year}, "study_type": study,
            "study_type_secondary": None, "core_finding": core, "concepts": concepts}


RECORDS = {
    "Alpha_2010": _rec("A Alpha", 2010, "Alpha found it.", methods=["SAM monolayer"], topics=["A/B ratio"]),
    "Beta_2005": _rec("B O'Beta", 2005, "Beta found it first.", topics=["SAM monolayers", "hydrophobicity"]),
}


@pytest.fixture()
def env(tmp_path: Path):
    corpus, index_dir, vault = tmp_path / "corpus", tmp_path / "index", tmp_path / "vault"
    corpus.mkdir()
    vault.mkdir()
    for stem, record in RECORDS.items():
        (corpus / f"{stem}.json").write_text(json.dumps(record))
    pass_a(corpus, index_dir)
    entries = _load_yaml(index_dir / INDEX_NAME)
    return corpus, vault, entries


def _pass_c(corpus: Path, vault: Path, entries, **kw):
    # The env fixture's pass A writes its index next to the corpus.
    kw.setdefault("layout", FLAT)
    return pass_c(corpus, vault, entries, load_notenames(corpus.parent / "index"), **kw)


def _hub(vault: Path, name: str) -> Path:
    return vault / HUB_DIR / f"{name}.md"


def test_second_run_writes_nothing(env):
    corpus, vault, entries = env
    first = _pass_c(corpus, vault, entries)
    assert len(first.written) == 3 and not first.failed
    again = _pass_c(corpus, vault, entries)
    assert again.written == [] and again.renamed == [] and again.deleted == [] and again.parked == []


def test_table_rows_year_order_buckets_and_surname_as_written(env):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    text = _hub(vault, "SAM monolayer").read_text()
    # Paper links use the note filename; Tagged as is the last column.
    assert "| Paper | Year | Study type | Core finding | Tagged as |" in text
    beta = text.index("[[Literature/Extractions/O'Beta - 2005\\|O'Beta 2005]] | 2005 | experimental "
                      "| Beta found it first. | topics |")
    alpha = text.index("[[Literature/Extractions/Alpha - 2010\\|Alpha 2010]] | 2010 | experimental "
                       "| Alpha found it. | methods |")
    assert beta < alpha and "papers: 2\n" in text and "year_first: 2005\nyear_last: 2010\n" in text
    assert "**Also written as:** SAM monolayers" in text


def test_persist_zone_user_keys_and_user_tags_survive(env):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    hub = _hub(vault, "hydrophobicity")
    text = hub.read_text().replace("## Notes\n", "## Notes\nMy synthesis.\n")
    text = text.replace("---\n\n<!--", "rating: 5\n---\n\n<!--", 1)
    text = text.replace("  - paper-concept/topics\n", "  - paper-concept/topics\n  - mine\n", 1)
    hub.write_text(text)
    record = dict(RECORDS["Beta_2005"], core_finding="A changed finding.")
    (corpus / "Beta_2005.json").write_text(json.dumps(record))
    assert _pass_c(corpus, vault, entries).written == ["hydrophobicity", "SAM monolayer"]   # Beta carries both
    after = hub.read_text()
    assert "My synthesis." in after and "A changed finding." in after and "\nrating: 5\n" in after
    assert "tags:\n  - paper-concept/topics\n  - mine\n" in after


def test_orphans_deleted_parked_or_blocked(env, caplog):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    hub_dir = vault / HUB_DIR
    clean = _hub(vault, "hydrophobicity").read_text()
    (hub_dir / "ghost untouched.md").write_text(clean)
    touched = clean.replace("## Notes\n", "## Notes\nkeep me\n")
    (hub_dir / "ghost touched.md").write_text(touched)
    (hub_dir / "ghost blocked.md").write_text(touched)
    (hub_dir / "_orphaned").mkdir()
    (hub_dir / "_orphaned" / "ghost blocked.md").write_text("already parked")
    with caplog.at_level(logging.WARNING):
        report = _pass_c(corpus, vault, entries)
    assert report.deleted == ["ghost untouched.md"]
    assert not (hub_dir / "ghost untouched.md").exists()
    assert (hub_dir / "_orphaned" / "ghost touched.md").read_text() == touched
    assert not (hub_dir / "ghost touched.md").exists()
    assert (hub_dir / "ghost blocked.md").read_text() == touched
    assert (hub_dir / "_orphaned" / "ghost blocked.md").read_text() == "already parked"
    assert "hub-orphan-blocked ghost blocked.md" in caplog.text and "hub-orphaned ghost touched.md" in caplog.text


def test_dry_run_changes_nothing(env):
    corpus, vault, entries = env
    report = _pass_c(corpus, vault, entries, dry_run=True)
    assert len(report.written) == 3 and not (vault / HUB_DIR).exists()


def test_case_only_change_renames_in_place_keeping_persist(env):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    old = _hub(vault, "SAM monolayer")
    text = old.read_text().replace("## Notes\n", "## Notes\ncase note\n")
    old.unlink()
    _hub(vault, "sam monolayer").write_text(text)
    report = _pass_c(corpus, vault, entries)
    assert report.renamed == ["sam monolayer.md -> SAM monolayer.md"] and report.deleted == []
    names = os.listdir(vault / HUB_DIR)
    assert "SAM monolayer.md" in names and "sam monolayer.md" not in names
    assert "case note" in _hub(vault, "SAM monolayer").read_text()


def test_slug_fallback_file_and_pass_b_link(env):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    hub = _hub(vault, "a-b-ratio")
    assert hub.exists() and "aliases:\n  - A/B ratio\n" in hub.read_text()
    # The default layout: below 3 papers, links point into the sparse folder.
    lines = render_concepts(RECORDS["Alpha_2010"], ConceptIndex(entries), "Alpha2010")
    assert "[[Literature/Connections/Concepts/Sparse/a-b-ratio|A/B ratio]]" in lines[1]
    assert lines[0] == "**Methods:** [[Literature/Connections/Concepts/Sparse/SAM monolayer|SAM monolayer]]"


def test_unresolved_concept_fails_whole_pass(env):
    corpus, vault, entries = env
    record = dict(RECORDS["Alpha_2010"], concepts={"methods": ["SAM monolayer", "brand new thing"]})
    (corpus / "Alpha_2010.json").write_text(json.dumps(record))
    with pytest.raises(RenderError, match="not in concepts.yaml"):
        _pass_c(corpus, vault, entries)
    assert not (vault / HUB_DIR).exists()


def test_paper_count_mismatch_fails_whole_pass(env):
    corpus, vault, entries = env
    broken = [dict(e, papers=e["papers"] + 1) if e["canonical"] == "hydrophobicity" else e for e in entries]
    with pytest.raises(RenderError, match="count mismatch"):
        _pass_c(corpus, vault, broken)
    assert not (vault / HUB_DIR).exists()


def test_papers_zero_entry_renders_absence_line(env):
    corpus, vault, entries = env
    extra = {"canonical": "mixed-mode chromatography", "slug": "mixed-mode-chromatography",
             "aliases": [], "kinds": [], "papers": 0, "first_seen": None}
    _pass_c(corpus, vault, [*entries, extra])
    text = _hub(vault, "mixed-mode chromatography").read_text()
    assert "No paper in the corpus carries this concept." in text and "| Paper |" not in text
    # Empty kinds: the Kinds line is omitted, the heading stays.
    assert "**Kinds:**" not in text and "# mixed-mode chromatography\n\n## Papers (0)\n" in text


@pytest.mark.parametrize("value,expected", [
    ("x" * 200, "x" * 200),
    ("word " * 39 + "abcd, tail", "word " * 39 + "abcd…"),     # 201+ chars: cut at the space after 'abcd,'
    ("y" * 230, "y" * 200 + "…"),                                   # no space: hard cut at 200
    (None, ""),
    ("  spaced \n out  ", "spaced out"),
])
def test_core_finding_cut(value, expected):
    assert cut_core_finding(value) == expected


def test_cut_space_exactly_at_200_keeps_200_chars():
    text = "a" * 200 + " more words"
    assert cut_core_finding(text) == "a" * 200 + "…"


def test_hand_made_note_in_hub_dir_never_touched_and_fails_at_a_live_name(env):
    corpus, vault, entries = env
    hub_dir = vault / HUB_DIR
    hub_dir.mkdir(parents=True)
    (hub_dir / "my scratch.md").write_text("hand made, no markers\n")
    (hub_dir / "hydrophobicity.md").write_text("---\nmine: 1\n---\nno hub block\n")
    report = _pass_c(corpus, vault, entries)
    assert (hub_dir / "my scratch.md").read_text() == "hand made, no markers\n"
    assert (hub_dir / "hydrophobicity.md").read_text() == "---\nmine: 1\n---\nno hub block\n"
    # At a name no live entry needs, hub-foreign (skipped, logged, not a failure); at a live
    # entry's name, the run fails. Neither file is touched.
    assert report.foreign == ["my scratch.md"] and report.failed == ["hydrophobicity"]
    assert report.deleted == [] and report.parked == []


def test_broken_hub_markers_still_fail(env):
    corpus, vault, entries = env
    _pass_c(corpus, vault, entries)
    for name in ("hydrophobicity", "SAM monolayer"):
        hub = _hub(vault, name)
        hub.write_text(hub.read_text().replace("<!-- MACHINE:END id=hub -->\n", ""))
    ghost = vault / HUB_DIR / "ghost.md"
    ghost.write_text(_hub(vault, "hydrophobicity").read_text())
    before = {p.name: p.read_text() for p in (vault / HUB_DIR).glob("*.md")}
    report = _pass_c(corpus, vault, entries)
    assert sorted(report.failed) == ["SAM monolayer", "ghost", "hydrophobicity"] and report.foreign == []
    for p in (vault / HUB_DIR).glob("*.md"):
        if p.name in before and p.stem != "a-b-ratio":
            assert p.read_text() == before[p.name]


@pytest.mark.parametrize("author,surname", [
    ("Pemblet, Orrin J.", "Pemblet"),
    ("Orrin J. Pemblet", "Pemblet"),
    ("O'Brien, Kate", "O'Brien"),
    ("  van der Berg , Jan", "van der Berg"),
])
def test_comma_surname_rule(author, surname):
    from zotwise.render.identity import first_author_surname
    record = {"bib": {"authors": [author], "year": 2010}}
    assert first_author_surname(record) == surname


def test_hub_label_uses_comma_surname_unescaped(tmp_path):
    corpus, vault, index_dir = tmp_path / "c", tmp_path / "v", tmp_path / "i"
    corpus.mkdir()
    (corpus / "Pemblet_x.json").write_text(json.dumps(_rec("Pemblet, Orrin J.", 2010, "f", topics=["water"])))
    (corpus / "Under_y.json").write_text(json.dumps(_rec("Snake_Case", None, "g", topics=["water"])))
    pass_a(corpus, index_dir)
    pass_pc = pass_c(corpus, vault, _load_yaml(index_dir / INDEX_NAME), load_notenames(index_dir), layout=FLAT)
    assert pass_pc.written == ["water"]
    text = _hub(vault, "water").read_text()
    assert "[[Literature/Extractions/Pemblet - 2010\\|Pemblet 2010]]" in text
    assert "[[Literature/Extractions/Snake_Case - n.d.\\|Snake_Case n.d.]]" in text
    # first_seen is the item key, which is the JSON's stem.
    assert "first_seen: Pemblet_x" in (index_dir / INDEX_NAME).read_text()


def test_see_also_from_briefing_listing_and_briefing_never_written(env):
    corpus, vault, entries = env
    briefing = vault / "Concepts"
    briefing.mkdir()
    (briefing / "Hydrophobicity.md").write_text("briefing note")
    before = os.stat(briefing / "Hydrophobicity.md").st_mtime_ns
    report = _pass_c(corpus, vault, entries)
    text = _hub(vault, "hydrophobicity").read_text()
    assert "**See also:** [[Concepts/Hydrophobicity|Hydrophobicity]] (briefing concept)" in text
    assert report.see_also == ["hydrophobicity"] and report.shadowed == []
    assert os.listdir(briefing) == ["Hydrophobicity.md"]
    assert (briefing / "Hydrophobicity.md").read_text() == "briefing note"
    assert os.stat(briefing / "Hydrophobicity.md").st_mtime_ns == before


def test_same_name_note_elsewhere_logged_as_shadowed(env, caplog):
    corpus, vault, entries = env
    (vault / "hydrophobicity.md").write_text("")
    with caplog.at_level(logging.WARNING):
        report = _pass_c(corpus, vault, entries)
    assert report.shadowed == ["hydrophobicity <- hydrophobicity.md"] and "hub-shadowed" in caplog.text


def test_paper_note_type_first_and_user_tags_kept(tmp_path):
    record = dict(RECORDS["Alpha_2010"], study_type_secondary="computational")
    keys = machine_keys(record, _VIEW, b"{}")
    assert list(keys)[0] == "type" and keys["type"] == "paper"
    assert keys["tags"] == ["paper/experimental", "paper/computational"]
    old = "citekey: Alpha2010\ntags:\n  - reading\n  - paper/stale\n  - later\nrating: 3\n"
    out = merge(old, keys, tmp_path / "Alpha_2010.md")
    assert "tags:\n  - paper/experimental\n  - paper/computational\n  - reading\n  - later\nrating: 3\n" in out
    assert out.startswith("type: paper\n") and merge(out, keys, tmp_path / "Alpha_2010.md") == out


@pytest.mark.parametrize("hub,briefing", [
    ("Concepts", "Concepts"),
    ("Concepts/Hubs", "Concepts"),
    ("Literature", "Literature/Concepts"),
    ("concepts", "Concepts"),
])
def test_path_guard_refuses_overlap(tmp_path, hub, briefing):
    with pytest.raises(RenderError, match="overlap"):
        check_paths(tmp_path, VaultLayout(PurePosixPath("Papers"), PurePosixPath(hub), PurePosixPath(briefing)))


def test_path_guard_accepts_configured_paths(tmp_path):
    check_paths(tmp_path)


def test_a_surname_with_a_pipe_or_bracket_cannot_break_the_hub_link():
    from zotwise.render.hub_render import _paper_cell, paper_row
    from zotwise.render.paths import DEFAULT_LAYOUT
    from zotwise.render.zotero_meta import PaperView
    record = {"bib": {"authors": ["Ann Smith"], "year": 2001}}
    view = PaperView("K", True, None, {"year": 2001}, ("Sm|ith [x]",), ())
    row = paper_row("K", record, ["topics"], "Smith - 2001.md", view)
    cell_text = _paper_cell(row, DEFAULT_LAYOUT)
    assert cell_text == f"[[{DEFAULT_LAYOUT.paper_dir}/Smith - 2001.md\\|Smith x 2001]]"
