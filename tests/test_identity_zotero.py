"""Identity by Zotero item key, Zotero metadata first, note names, renames, migration."""

import json
import logging
from pathlib import Path

import pytest

from zotwise.migrate import run_migrate
from zotwise.render.errors import RenderError
from zotwise.render.frontmatter import machine_keys, merge
from zotwise.render.identity import NameInput, note_names
from zotwise.render.paths import HUB_SPARSE_DIR, PAPER_DIR
from zotwise.render.passes import INDEX_NAME, NOTENAMES_NAME, _load_yaml, load_notenames, pass_a, pass_b
from zotwise.render.hubs import pass_c
from zotwise.render.zotero_meta import mismatch, normalize_for_compare, paper_view, strip_html

from conftest import zotero_item


def _rec(title, authors, year, venue="J. Chrom.", doi="10.1/json", topics=("water",)) -> dict:
    return {"source": {"path": "papers/x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": title, "authors": list(authors), "year": year, "venue": venue, "doi": doi},
            "study_type": "experimental", "core_finding": f"{title} found.", "concepts": {"topics": list(topics)}}


# Zotero first, JSON second, field by field.

def test_zotero_wins_field_by_field_and_json_fills_gaps():
    record = _rec("JSON title", ["Ann Json"], 2001, venue="JSON venue", doi="10.1/json")
    item = zotero_item("K1", "Zotero <i>title</i>", [("Zoe", "Zot"), ("Bo", "Second")], None,
                       publication_title=None, doi="10.1/zot", doi_source="DOI")
    view = paper_view("K1", record, {"K1": item})
    assert view.bib["title"] == "Zotero title"                      # HTML stripped
    assert view.bib["authors"] == ["Zoe Zot", "Bo Second"]          # First Last, in order
    assert view.bib["year"] == 2001                                  # Zotero date empty: JSON
    assert view.bib["venue"] == "JSON venue"                         # Zotero venue empty: JSON
    assert view.bib["doi"] == "10.1/zot"
    assert view.in_zotero and view.attachment_key == "ATT00001"


def test_doi_from_extra_is_not_the_doi_field():
    item = zotero_item("K1", "T", [("A", "B")], 2001, doi="10.1/extra", doi_source="extra")
    assert paper_view("K1", _rec("T", ["A B"], 2001), {"K1": item}).bib["doi"] == "10.1/json"


@pytest.mark.parametrize("item_type,expected", [
    ("journalArticle", "Pub"), ("bookSection", "Book"), ("report", "Inst"), ("conferencePaper", "Proc"),
])
def test_venue_by_item_type(item_type, expected):
    item = zotero_item("K1", "T", [("A", "B")], 2001, item_type=item_type,
                       publication_title="Pub", book_title="Book", institution="Inst", proceedings_title="Proc")
    assert paper_view("K1", _rec("T", ["A B"], 2001), {"K1": item}).bib["venue"] == expected


def test_strip_html_keeps_text_and_literal_angle_brackets():
    assert strip_html("Probing IgG1 F<sub>C</sub> and <span style=\"x\">x</span><sup>2</sup>") == \
        "Probing IgG1 FC and x2"
    assert strip_html("<i>N</i> ⋅log( <b>N</b> )") == "N ⋅log( N )"
    assert strip_html("p < 0.05 and q > 1") == "p < 0.05 and q > 1"


# Metadata mismatch.

@pytest.mark.parametrize("z_title,j_title", [
    ("Protein–ligand interactions", "Protein−Ligand Interactions"),       # en dash vs minus, case
    ("Effects of glycine on retention", "Effects of Glycine on Retention"),
    ("Probing <i>IgG1</i>:  a study", "Probing IgG1: A Study"),            # HTML, whitespace, colon
])
def test_cosmetic_title_differences_do_not_count(z_title, j_title):
    item = zotero_item("K1", z_title, [("A", "Bee")], 2001)
    assert mismatch(_rec(j_title, ["A Bee"], 2001), item) == ()


def test_each_mismatch_field_in_order():
    item = zotero_item("K1", "Interplay of salt and ligand density", [("W.", "Ostlethwaite")], 1989)
    record = _rec("Interplay of salt and ligand density: effect of buffers", ["Pell Dravecki"], 1990)
    assert mismatch(record, item) == ("title", "first_author", "year")
    view = paper_view("K1", record, {"K1": item})
    assert machine_keys({**record, "bib": view.bib}, view, b"{}")["metadata_mismatch"] == \
        ["title", "first_author", "year"]


def test_comma_author_and_empty_sides_are_not_mismatches():
    item = zotero_item("K1", "", [], None)
    assert mismatch(_rec("T", ["Fennimoor, Ilsa J."], 2010), item) == ()
    item = zotero_item("K1", "T", [("Ilsa J.", "Fennimoor")], 2010)
    assert mismatch(_rec("T", ["Fennimoor, Ilsa J."], 2010), item) == ()
    assert normalize_for_compare("A−B  c") == "abc"


def test_compare_drops_whitespace_punctuation_and_symbols():
    # Z, P and S removed, so spacing around tags and dash variants match.
    assert normalize_for_compare("Probing F<sub>C</sub> +  binding") == normalize_for_compare("Probing FC+binding")
    assert normalize_for_compare("pH−dependent ≈ 5 °C") == normalize_for_compare("pH-dependent 5C")
    assert normalize_for_compare("a\tb\nc") == "abc"
    item = zotero_item("K1", "Salt near <i>mixed</i> ligands: a study", [("A", "B")], 2001)
    assert mismatch(_rec("Salt near mixed ligands - a study", ["A B"], 2001), item) == ()


# Note filenames.

def _n(key, surnames, year, title="One two three four five six"):
    return NameInput(key, tuple(surnames), year, title)


def test_filename_rules():
    names = note_names([_n("K1", ["Tarrowby"], 1993), _n("K2", ["Marrowind", "Corvallin"], 2011),
                        _n("K3", ["Marrowind", "Oskeline", "Corvallin"], 2011), _n("K4", ["Quillfeather", "X", "Y", "Z"], None),
                        _n("K5", [], 2000)])
    assert names == {"K1": "Tarrowby - 1993", "K2": "Marrowind and Corvallin - 2011", "K3": "Marrowind et al. - 2011",
                     "K4": "Quillfeather et al. - n.d.", "K5": "Unknown - 2000"}


def test_collision_appends_title_words_to_every_member_then_key():
    names = note_names([
        _n("K1", ["Hollinstall", "A", "B"], 2015, "Mapping the resin space: for invented ligands"),
        _n("K2", ["Hollinstall", "A", "B"], 2015, "The role of spacer length"),
        _n("K3", ["Tesserly", "A", "B"], 2012, "Same five words here now"),
        _n("K4", ["tesserly", "A", "B"], 2012, "Same five words here now really"),
        _n("K5", ["Hollinstall"], 2015),
    ])
    # ":" is a forbidden filename character and is removed before the words are counted.
    assert names["K1"] == "Hollinstall et al. - 2015 - Mapping the resin space for"
    assert names["K2"] == "Hollinstall et al. - 2015 - The role of spacer length"
    assert names["K3"] == "Tesserly et al. - 2012 - Same five words here now (K3)"
    assert names["K4"] == "tesserly et al. - 2012 - Same five words here now (K4)"   # casefold collision
    assert names["K5"] == "Hollinstall - 2015"                                             # different base name


def test_filename_title_words_come_from_stripped_title_without_forbidden_chars(tmp_path):
    corpus = tmp_path / "c"
    corpus.mkdir()
    for key in ("K1", "K2"):
        (corpus / f"{key}.json").write_text(json.dumps(_rec("x", ["A Amb", "B C", "D E"], 2021)))
    snap = {"K1": zotero_item("K1", "Probing IgG4 F<sub>C</sub> –resin: nano", [("A", "Ambrevane")] * 3, 2021),
            "K2": zotero_item("K2", "Location of favoured [ligand] regions", [("A", "Ambrevane")] * 3, 2021)}
    pass_a(corpus, tmp_path / "i", None, snap)
    assert load_notenames(tmp_path / "i") == {
        "K1": "Ambrevane et al. - 2021 - Probing IgG4 FC –resin nano",
        "K2": "Ambrevane et al. - 2021 - Location of favoured ligand regions"}
    rows = _load_yaml(tmp_path / "i" / NOTENAMES_NAME)
    assert [r["item_key"] for r in rows] == ["K1", "K2"]


# Pass B end to end: finding, renaming, rendering.

@pytest.fixture()
def env(tmp_path: Path):
    corpus, index, vault = tmp_path / "corpus", tmp_path / "index", tmp_path / "vault"
    corpus.mkdir()
    (corpus / "AAAA1111.json").write_text(json.dumps(_rec("Tarrowby title", ["Tom Tarrowby", "Lee Ambleside"], 1993)))
    (corpus / "BBBB2222.json").write_text(json.dumps(_rec("Gone paper", ["Kim Gone"], 2000)))
    snap = {"AAAA1111": zotero_item("AAAA1111", "Gradient <i>elution</i> maps", [("T.", "Tarrowby"), ("L.", "Ambleside")],
                                    1993, publication_title="J. Test Phys.", doi="10.1/gem", doi_source="DOI",
                                    attachment_key="PDFKEY01")}
    pass_a(corpus, index, None, snap)
    return corpus, index, vault, snap


def _notes(vault: Path) -> Path:
    return vault / PAPER_DIR


def test_new_notes_named_and_rendered_with_zotero_metadata(env):
    corpus, index, vault, snap = env
    assert pass_b(corpus, vault, index, snap) == 0
    text = (_notes(vault) / "Tarrowby and Ambleside - 1993.md").read_text()
    assert text.startswith("---\ntype: paper\nzotero_key: AAAA1111\nattachment_key: PDFKEY01\ntitle: Gradient elution maps\n")
    assert "\n# Gradient elution maps\nT. Tarrowby, L. Ambleside. *J. Test Phys.*, 1993." in text
    assert ("Supporting information: not recorded. [Open in Zotero](zotero://select/library/items/AAAA1111)"
            " · [Open PDF](zotero://open-pdf/library/items/PDFKEY01)") in text
    assert "\npdf_sha256:\nmetadata_mismatch:\n  - title\nin_zotero: true\ntags:\n" in text
    assert "citekey" not in text and "source_pdf" not in text and "> [!warning]" not in text


def test_item_not_in_zotero_renders_from_json_with_warning(env):
    corpus, index, vault, snap = env
    pass_b(corpus, vault, index, snap)
    text = (_notes(vault) / "Gone - 2000.md").read_text()
    assert "\nattachment_key:\n" in text                    # null: no PDF attachment to point at
    assert "in_zotero: false" in text and "metadata_mismatch: []" in text
    assert "# Gone paper\n> [!warning] This paper is no longer in the Zotero library.\n\nKim Gone." in text
    assert "[Open in Zotero](zotero://select/library/items/BBBB2222)" in text and "Open PDF" not in text
    # Restored in Zotero: the line goes and in_zotero flips back on the next render.
    snap["BBBB2222"] = zotero_item("BBBB2222", "Gone paper", [("Kim", "Gone")], 2000)
    pass_b(corpus, vault, index, snap)
    text = (_notes(vault) / "Gone - 2000.md").read_text()
    assert "in_zotero: true" in text and "[!warning]" not in text


def test_rename_keeps_every_byte_outside_machine_blocks(env):
    corpus, index, vault, snap = env
    pass_b(corpus, vault, index, snap)
    old = _notes(vault) / "Tarrowby and Ambleside - 1993.md"
    persist = "## Notes\nTarrowby's entry: 458 characters of my own reading.\n\n## Verification\nchecked\n"
    text = old.read_text().replace("## Notes\n\n## Verification\n", persist)
    text = text.replace("tags:\n", "rating: 5\ntags:\n") + "\ntrailing human line\n"
    moved = _notes(vault) / "Some old stem.md"
    moved.write_text(text)
    old.unlink()
    assert pass_b(corpus, vault, index, snap) == 0
    assert not moved.exists()
    after = old.read_text()
    assert persist in after and "rating: 5\n" in after and after.endswith("\ntrailing human line\n")
    assert pass_b(corpus, vault, index, snap) == 0 and old.read_text() == after


def test_two_notes_with_one_key_fail_the_whole_pass(env):
    corpus, index, vault, snap = env
    pass_b(corpus, vault, index, snap)
    src = _notes(vault) / "Tarrowby and Ambleside - 1993.md"
    (_notes(vault) / "copy.md").write_text(src.read_text())
    before = {p.name: p.read_text() for p in _notes(vault).glob("*.md")}
    with pytest.raises(RenderError, match="share a zotero_key"):
        pass_b(corpus, vault, index, snap)
    assert {p.name: p.read_text() for p in _notes(vault).glob("*.md")} == before


def test_unmigrated_note_stops_pass_b(env):
    corpus, index, vault, snap = env
    _notes(vault).mkdir(parents=True)
    (_notes(vault) / "Tarrowby_et_al-1993.md").write_text("---\ncitekey: Tarrowby1993\n---\nbody\n")
    with pytest.raises(RenderError, match="migrate-keys"):
        pass_b(corpus, vault, index, snap)


def test_target_name_taken_by_another_file_fails_that_note_only(env, caplog):
    corpus, index, vault, snap = env
    _notes(vault).mkdir(parents=True)
    (_notes(vault) / "Gone - 2000.md").write_text("my own note\n")
    with caplog.at_level(logging.ERROR):
        assert pass_b(corpus, vault, index, snap) == 1
    assert (_notes(vault) / "Gone - 2000.md").read_text() == "my own note\n"
    assert (_notes(vault) / "Tarrowby and Ambleside - 1993.md").exists() and "already exists" in caplog.text


def test_citekey_and_source_pdf_deleted_on_render(tmp_path):
    record = _rec("T", ["A B"], 2001)
    view = paper_view("K1", record, {})
    out = merge("citekey: B2001\nsource_pdf: papers/x.pdf\nmine: 1\n", machine_keys(record, view, b"{}"),
                tmp_path / "n.md")
    assert "citekey" not in out and "source_pdf" not in out and out.endswith("mine: 1\n")
    assert out.startswith("type: paper\nzotero_key: K1\nattachment_key:")


def test_hub_links_use_note_names(env):
    corpus, index, vault, snap = env
    pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index))
    text = (vault / HUB_SPARSE_DIR / "water.md").read_text()
    # The label stays the JSON surname and year.
    assert "[[Literature/Extractions/Tarrowby and Ambleside - 1993\\|Tarrowby 1993]]" in text
    assert "first_seen: AAAA1111" in (index / INDEX_NAME).read_text()


# migrate-keys.

@pytest.fixture()
def mig(tmp_path: Path):
    data, vault = tmp_path / "data", tmp_path / "vault"
    corpus, logs, notes = data / "out" / "0.5.2", data / "logs" / "0.5.2", vault / PAPER_DIR
    for d in (corpus, logs, notes, data / "zotero"):
        d.mkdir(parents=True)
    (corpus / "Tarrowby_et_al-1993.json").write_bytes(b'{"bib": {"title": "x"}}  \n')
    (corpus / "Quillfeather_et_al-2003.json").write_bytes(b'{"bib": {}}')
    (logs / "Tarrowby_et_al-1993.log").write_text("transcript")
    note = "---\ntype: paper\ncitekey: Tarrowby1993\ntitle: 'Quoted: title'\ntags:\n  - paper/x\n---\nbody\n"
    (notes / "Tarrowby_et_al-1993.md").write_text(note)
    lab = {"papers": [{"stem": "Tarrowby_et_al-1993", "status": "matched", "item_key": "TEST0042"},
                      {"stem": "Quillfeather_et_al-2003", "status": "matched", "item_key": "TEST0102"}]}
    (data / "zotero" / "lab_match.json").write_text(json.dumps(lab))
    return data, vault, note


def _tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_migrate_renames_bytes_unchanged_and_keys_notes(mig):
    data, vault, note = mig
    before = _tree(data)
    assert run_migrate("0.5.2", data, vault, dry_run=True) == 0
    assert _tree(data) == before                                         # dry run changes nothing
    assert run_migrate("0.5.2", data, vault) == 0
    out = data / "out" / "0.5.2"
    assert sorted(p.name for p in out.iterdir()) == ["TEST0042.json", "TEST0102.json"]
    assert (out / "TEST0042.json").read_bytes() == before["out/0.5.2/Tarrowby_et_al-1993.json"]
    assert (data / "logs" / "0.5.2" / "TEST0042.log").read_text() == "transcript"
    keyed = (vault / PAPER_DIR / "Tarrowby_et_al-1993.md").read_text()
    assert keyed == note.replace("type: paper\n", "type: paper\nzotero_key: TEST0042\n")
    # Idempotent: a second run finds everything done and changes nothing.
    after = (_tree(data), _tree(vault))
    assert run_migrate("0.5.2", data, vault) == 0
    assert (_tree(data), _tree(vault)) == after


def test_migrate_stops_on_unmatched_stem_and_changes_nothing(mig, caplog):
    data, vault, _ = mig
    (data / "out" / "0.5.2" / "Stranger-2020.json").write_text("{}")
    before = (_tree(data), _tree(vault))
    with caplog.at_level(logging.ERROR):
        assert run_migrate("0.5.2", data, vault) == 1
    assert (_tree(data), _tree(vault)) == before
    assert "Stranger-2020.json: stem has no match" in caplog.text


def test_migrate_then_render_renames_note_and_drops_citekey(mig):
    data, vault, _ = mig
    run_migrate("0.5.2", data, vault)
    corpus = data / "out" / "0.5.2"
    (corpus / "TEST0042.json").write_text(json.dumps(_rec("Gradient", ["Tom Tarrowby"], 1993)))
    (corpus / "TEST0102.json").write_text(json.dumps(_rec("Salt", ["Odile Quillfeather"], 2003)))
    note = vault / PAPER_DIR / "Tarrowby_et_al-1993.md"
    note.write_text(note.read_text().replace("---\nbody\n", "---\n\n<!-- MACHINE:BEGIN id=head -->\n"
                                             "<!-- MACHINE:END id=head -->\n\n<!-- PERSIST:BEGIN -->\n## Notes\nmine\n"
                                             "<!-- PERSIST:END -->\n\n<!-- MACHINE:BEGIN id=tail -->\n"
                                             "<!-- MACHINE:END id=tail -->\n"))
    pass_a(corpus, data / "index", None, {})
    assert pass_b(corpus, vault, data / "index", {}) == 0
    names = sorted(p.name for p in (vault / PAPER_DIR).glob("*.md"))
    assert names == ["Quillfeather - 2003.md", "Tarrowby - 1993.md"]
    text = (vault / PAPER_DIR / "Tarrowby - 1993.md").read_text()
    assert "## Notes\nmine\n" in text and "citekey" not in text and "zotero_key: TEST0042" in text
