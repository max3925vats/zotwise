"""Key References heading and links, Cited by (in this library), inputs."""

import json
from pathlib import Path

from zotwise.ingest.render_step import corpus_fingerprint
from zotwise.refs.crossref import string_hash
from zotwise.refs.graph import view_from
from zotwise.render.citations import CitationContext
from zotwise.render.passes import load_notenames, pass_a, render_notes
from zotwise.render.paths import PAPER_DIR
from zotwise.render.tail import render_tail

from conftest import zotero_item

REF_NOTE, REF_ZOT, REF_DOI, REF_NONE = (
    "Vexler, J.; Quorin, S. Invented presentation. Biotechnol. Prog. 2015, 31, 1.",
    "Thornell, M. A. Invented phase modifiers. J. Chromatogr. A 2016, 1, 2.",
    "Harlow, J. Invented resin model. J. Comput. Chem. 2004, 25, 1157.",
    "Somebody, X. Unresolved_thing [1]. 1999.",
)
SNAPSHOT = {
    "VEX15": zotero_item("VEX15", "Mapping the invented property", [("J.", "Vexler"), ("S.", "Quorin"), ("M.", "Ashby")],
                         2015, doi="10.1/vex"),
    "QUO15": zotero_item("QUO15", "Quorin paper", [("S.", "Quorin")], 2015, doi="10.1/quo"),
    "THO16": zotero_item("THO16", "Thornell paper", [("M.", "Thornell"), ("S.", "Pask")], 2016, doi="10.1/tho"),
    "AAA14": zotero_item("AAA14", "Aaa paper", [("A.", "Zed")], 2014, doi="10.1/aaa"),
    "ME2010": zotero_item("ME2010", "This paper", [("W.", "Delmore")], 2010, doi="10.1/me"),
}
NOTENAMES = {"VEX15": "Vexler et al. - 2015 - Mapping the invented property for", "QUO15": "Quorin - 2015",
             "ME2010": "Delmore - 2010", "AAA14": "Zed - 2014"}


def _record(*refs: str) -> dict:
    return {"key_citations": [{"ref_marker": str(i + 1), "reference_string": r, "relation": "background",
                               "citing_sentence": "As shown."} for i, r in enumerate(refs)]}


def _row(citing, cited, doi, openalex=0, key=0, hashes=(), relations=()):
    return {"citing_key": citing, "cited_key": cited, "doi": doi, "in_openalex": openalex, "key_citation": key,
            "ref_markers": ["1"] * len(hashes), "ref_hashes": list(hashes), "relations": list(relations)}


ROWS = [
    _row("ME2010", "VEX15", "10.1/vex", key=1, hashes=[string_hash(REF_NOTE)], relations=["method_borrowed"]),
    _row("ME2010", "THO16", "10.1/tho", key=1, hashes=[string_hash(REF_ZOT)], relations=["background"]),
    _row("ME2010", None, "10.5555/jcc.test.0001", key=1, hashes=[string_hash(REF_DOI)], relations=["background"]),
    # Papers citing ME2010: one by both layers with two relations, one OpenAlex only, one not extracted.
    _row("VEX15", "ME2010", "10.1/me", openalex=1, key=1, hashes=["h1", "h2"], relations=["method_borrowed", "contrasts"]),
    _row("QUO15", "ME2010", "10.1/me", openalex=1),
    _row("THO16", "ME2010", "10.1/me", openalex=1),
    _row("AAA14", "ME2010", "10.1/me", key=1, hashes=["h3"], relations=["background"]),
]


def _ctx(rows=ROWS, has_list=("VEX15", "QUO15", "THO16")) -> CitationContext:
    return CitationContext(view_from(rows, set(has_list)), NOTENAMES, SNAPSHOT)


def _tail(record, ctx, key="ME2010") -> str:
    return render_tail(record, key, ctx)


def test_key_references_heading_and_callout_title():
    tail = _tail(_record(REF_NONE), _ctx())
    assert "## Key References\n\n> [!abstract]- Key references (1)\n" in tail and "## References" not in tail


def test_empty_forms_keep_wording_under_new_heading():
    assert "## Key References\n\nNo key citations recorded." in _tail({"key_citations": []}, _ctx())
    assert "## Key References\n\nNot recorded at this skill version." in _tail({}, _ctx())


def test_one_link_per_reference_note_then_zotero_then_doi_then_nothing():
    tail = _tail(_record(REF_NOTE, REF_ZOT, REF_DOI, REF_NONE), _ctx())
    assert (f"> **[1]** {REF_NOTE} · [[{PAPER_DIR}/Vexler et al. - 2015 - Mapping the invented property for|note]]\n"
            in tail)
    assert "> **[2]** Thornell, M. A. Invented phase modifiers. J. Chromatogr. A 2016, 1, 2. · " \
           "[Zotero](zotero://select/library/items/THO16)\n" in tail
    assert "1157. · [doi](<https://doi.org/10.5555/jcc.test.0001>)\n" in tail
    # Unresolved: the verbatim (escaped) string and nothing after it.
    assert "> **[4]** Somebody, X. Unresolved\\_thing \\[1\\]. 1999.\n" in tail


def test_no_links_before_any_resolution():
    tail = _tail(_record(REF_NOTE), CitationContext(None, NOTENAMES, SNAPSHOT))
    assert "|note]]" not in tail and "## Cited by (in this library)\n\nNot resolved yet." in tail


def test_cited_by_lines_relations_order_and_sources():
    tail = _tail(_record(), _ctx())
    cited = tail[tail.index("## Cited by (in this library)"):]
    assert cited == (
        "## Cited by (in this library)\n\n"
        "> [!quote]- Cited by (4)\n"
        f"> - [[{PAPER_DIR}/Zed - 2014|Zed 2014]] · key: *background*\n"
        f"> - [[{PAPER_DIR}/Quorin - 2015|Quorin 2015]]\n"
        f"> - [[{PAPER_DIR}/Vexler et al. - 2015 - Mapping the invented property for|Vexler et al. 2015]]"
        " · key: *method\\_borrowed, contrasts*\n"
        "> - [Thornell and Pask 2016](zotero://select/library/items/THO16) (not extracted)\n\n"
        "Sources: OpenAlex reference lists and key citations.")


def test_cited_by_key_citations_only_when_no_citing_item_has_an_openalex_list():
    rows = [_row("AAA14", "ME2010", "10.1/me", key=1, hashes=["h3"], relations=["background"])]
    assert _tail(_record(), _ctx(rows, has_list=())).endswith("Sources: key citations only.")


def test_cited_by_always_renders():
    tail = _tail(_record(), _ctx(rows=[]))
    assert tail.endswith("## Cited by (in this library)\n\nNot cited by any paper in the library.")


def test_cited_by_follows_key_references_in_tail():
    tail = _tail(_record(REF_NOTE), _ctx())
    assert tail.index("## Not extracted") < tail.index("## Key References") < tail.index("## Cited by")


def test_rerender_with_refs_keeps_persist_zone_and_second_run_writes_nothing(tmp_path: Path):
    corpus, index, vault = tmp_path / "c", tmp_path / "i", tmp_path / "v"
    corpus.mkdir()
    (vault / PAPER_DIR).mkdir(parents=True)
    (corpus / "ME2010.json").write_text(json.dumps({
        "source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 1}, "bib": {"authors": ["W Delmore"], "year": 2010},
        "study_type": "experimental", "core_finding": "Found.", "concepts": {}, **_record(REF_NOTE)}))
    pass_a(corpus, index, None, SNAPSHOT)
    render_notes(corpus, vault, index, SNAPSHOT)
    note = vault / PAPER_DIR / f"{load_notenames(index)['ME2010']}.md"
    text = note.read_text().replace("## Notes\n", "## Notes\nmine\n")
    note.write_text(text)
    view = view_from(ROWS, {"VEX15"})
    assert render_notes(corpus, vault, index, SNAPSHOT, view).changed == ["ME2010"]
    after = note.read_text()

    def zone(t: str) -> str:
        return t[t.index("<!-- PERSIST:BEGIN"):t.index("<!-- PERSIST:END")]

    assert zone(after) == zone(text) and "mine" in zone(after)
    assert "Cited by (4)" in after
    assert render_notes(corpus, vault, index, SNAPSHOT, view).changed == []


def test_render_fingerprint_includes_the_reference_layer(tmp_path: Path):
    inventory = {"items": []}
    a = corpus_fingerprint(inventory, tmp_path, None)
    b = corpus_fingerprint(inventory, tmp_path, view_from(ROWS, set()).digest)
    c = corpus_fingerprint(inventory, tmp_path, view_from(ROWS[:1], set()).digest)
    assert len({a, b, c}) == 3
