"""Hand-written text in paper notes survives every rename and render.

Each test pins one way a rename or render could lose or misplace hand-written text.
"""

import json
import os
import unicodedata
from pathlib import Path

import pytest

from zotwise.render.concepts import ConceptIndex
from zotwise.render.errors import RenderError
from zotwise.render.frontmatter import merge
from zotwise.render.identity import NameInput, fold, note_names
from zotwise.render.note_io import find_markers, write_if_changed
from zotwise.render.passes import INDEX_NAME, _load_yaml, pass_a, pass_b, render_one
from zotwise.render.paths import PAPER_DIR

from conftest import zotero_item

PERSIST = "## Notes\nMy own reading, 400 words.\n\n## Verification\nchecked p. 3\n"


def _rec(title: str, author: str, year: int, core: str = "Found.") -> dict:
    return {"source": {"path": "x.pdf", "skill_version": "0.5.2", "pages": 3},
            "bib": {"title": title, "authors": [author], "year": year, "venue": "V", "doi": None},
            "study_type": "experimental", "core_finding": core, "concepts": {"topics": ["water"]}}


class Lib:
    """A corpus, its index, a vault and a snapshot; `run` is pass A then pass B."""

    def __init__(self, root: Path) -> None:
        self.corpus, self.index, self.vault = root / "corpus", root / "index", root / "vault"
        self.corpus.mkdir()
        self.snap: dict = {}

    def add(self, key: str, author: str, year: int, title: str = "A title", core: str = "Found.") -> None:
        first, last = author.split()
        (self.corpus / f"{key}.json").write_text(json.dumps(_rec(title, author, year, core)))
        self.snap[key] = zotero_item(key, title, [(first, last)], year)

    def run(self) -> int:
        pass_a(self.corpus, self.index, None, self.snap)
        return pass_b(self.corpus, self.vault, self.index, self.snap)

    @property
    def notes(self) -> Path:
        return self.vault / PAPER_DIR

    def note(self, name: str) -> Path:
        return self.notes / f"{name}.md"

    def write_persist(self, name: str) -> str:
        text = self.note(name).read_text().replace("## Notes\n\n## Verification\n", PERSIST)
        self.note(name).write_text(text)
        return text

    def tree(self) -> dict:
        return {p.name: p.read_bytes() for p in self.notes.iterdir() if p.is_file()}


@pytest.fixture()
def lib(tmp_path: Path) -> Lib:
    return Lib(tmp_path)


# Blocked renames settle to a fixed point before any move.

def test_blocked_note_keeps_its_path_and_no_other_note_moves_onto_it(lib):
    lib.add("BBBB0001", "Ann Smith", 2020)
    lib.add("AAAA0001", "Bob Jones", 2020)
    assert lib.run() == 0
    b_text = lib.write_persist("Smith - 2020")
    lib.snap["BBBB0001"]["year"] = 2021          # B now wants "Smith - 2021", which a user note holds
    lib.note("Smith - 2021").write_text("my own note, not a paper\n")
    lib.snap["AAAA0001"]["creators"][0]["last"] = "Smith"   # A now wants B's current name
    assert lib.run() == 1
    assert lib.note("Smith - 2020").read_text() == b_text
    assert lib.note("Smith - 2021").read_text() == "my own note, not a paper\n"
    assert lib.note("Jones - 2020").exists()


def test_new_paper_never_renders_into_a_blocked_papers_note(lib):
    lib.add("BBBB0001", "Ann Smith", 2020)
    assert lib.run() == 0
    b_text = lib.write_persist("Smith - 2020")
    lib.snap["BBBB0001"]["year"] = 2021
    lib.note("Smith - 2021").write_text("my own note\n")
    lib.add("AAAA0001", "Cy Smith", 2020)        # a new paper wanting B's current name
    assert lib.run() == 1
    assert lib.note("Smith - 2020").read_text() == b_text
    assert "zotero_key: BBBB0001" in b_text


def test_render_one_refuses_a_note_with_another_zotero_key(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    lib.add("BBBB0001", "Bob Jones", 2021)
    assert lib.run() == 0
    target = lib.note("Smith - 2020")
    before = target.read_bytes()
    index = ConceptIndex(_load_yaml(lib.index / INDEX_NAME))
    with pytest.raises(RenderError, match="zotero_key"):
        render_one(lib.corpus / "BBBB0001.json", target, index, lib.snap)
    assert target.read_bytes() == before


# The rename safety rules fail the pass, naming the file.

def test_unparseable_frontmatter_fails_the_pass_and_writes_nothing(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    note = lib.note("Smith - 2020")
    note.write_text(note.read_text().replace("title: A title\n", "title: [unclosed\n"))
    lib.snap["AAAA0001"]["year"] = 2022          # a name change: a fresh note would appear beside it
    before = lib.tree()
    with pytest.raises(RenderError, match="Smith - 2020.md"):
        lib.run()
    assert lib.tree() == before


def test_note_with_a_key_in_a_subfolder_fails_the_pass(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    sub = lib.notes / "read"
    sub.mkdir()
    lib.note("Smith - 2020").rename(sub / "Smith - 2020.md")
    before = lib.tree()
    with pytest.raises(RenderError, match="read/Smith - 2020.md"):
        lib.run()
    assert lib.tree() == before and (sub / "Smith - 2020.md").exists()


def test_subfolder_without_keyed_notes_is_fine(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    (lib.notes / "drafts").mkdir(parents=True)
    (lib.notes / "drafts" / "idea.md").write_text("no frontmatter\n")
    assert lib.run() == 0


def test_leftover_renaming_file_is_finished_when_its_target_is_free(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    text = lib.write_persist("Smith - 2020")
    lib.note("Smith - 2020").rename(lib.notes / ".Old name.md.renaming")   # killed between the phases
    assert lib.run() == 0
    assert not (lib.notes / ".Old name.md.renaming").exists()
    assert PERSIST in lib.note("Smith - 2020").read_text()
    assert lib.note("Smith - 2020").read_text() == text


def test_leftover_renaming_file_with_a_taken_target_fails_the_pass(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    leftover = lib.notes / ".Old name.md.renaming"
    os.link(lib.note("Smith - 2020"), leftover)
    lib.note("Smith - 2020").write_text("someone else's file\n")
    before = lib.tree()
    with pytest.raises(RenderError, match=r"\.Old name\.md\.renaming"):
        lib.run()
    assert lib.tree() == before


# NFC, then casefold, for every filename comparison.

def test_nfc_and_nfd_surnames_collide_and_get_distinct_names():
    nfc, nfd = unicodedata.normalize("NFC", "Müller"), unicodedata.normalize("NFD", "Müller")
    names = note_names([NameInput("K1", (nfc,), 2020, "First paper title here"),
                        NameInput("K2", (nfd,), 2020, "Second paper title here")])
    assert fold(names["K1"]) != fold(names["K2"])
    assert names["K1"].endswith("First paper title here")


def test_nfd_note_on_disk_counts_as_its_nfc_name(lib):
    lib.add("AAAA0001", "Jo Müller", 2020)
    assert lib.run() == 0
    nfc = lib.note("Müller - 2020")
    text = lib.write_persist("Müller - 2020")
    nfd = lib.notes / unicodedata.normalize("NFD", "Müller - 2020.md")
    nfc.rename(nfd)
    assert lib.run() == 0
    (only,) = [p for p in lib.notes.iterdir()]
    assert fold(only.name) == fold("Müller - 2020.md") and only.read_text() == text


# Marker lines only in their defined form; generated text checked before writing.

def test_machine_text_in_notes_is_ordinary_text(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    note = lib.note("Smith - 2020")
    note.write_text(note.read_text().replace("## Notes\n", "## Notes\nsee MACHINE: and <!-- MACHINE: x -->\n"))
    lib.add("AAAA0001", "Ann Smith", 2020, core="Changed.")
    assert lib.run() == 0
    assert "see MACHINE: and <!-- MACHINE: x -->" in note.read_text()
    assert lib.run() == 0


def test_marker_lines_ignore_surrounding_whitespace():
    body = "  <!-- MACHINE:BEGIN id=head -->\t\nx\n<!-- MACHINE:END id=head -->  \n"
    assert set(find_markers(body, Path("n.md"), ("head",))) == {"head"}


def test_generated_text_that_reads_as_a_marker_is_refused(lib):
    lib.add("AAAA0001", "Ann Smith", 2020, core="Fine.\n<!-- MACHINE:END id=head -->\nmore")
    assert lib.run() == 1
    assert not lib.note("Smith - 2020").exists()


# Smaller cases: line endings, and the rest of the rename and write rules.

def test_crlf_in_hand_written_text_survives_a_changing_render(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    note = lib.note("Smith - 2020")
    data = note.read_bytes().replace(b"## Notes\n", b"## Notes\nline one\r\nline two\rend\n")
    note.write_bytes(data)
    lib.add("AAAA0001", "Ann Smith", 2020, core="Changed.")
    assert lib.run() == 0
    assert b"line one\r\nline two\rend\n" in note.read_bytes()


def test_deleted_persist_markers_do_not_add_a_second_zone(lib):
    lib.add("AAAA0001", "Ann Smith", 2020)
    assert lib.run() == 0
    note = lib.note("Smith - 2020")
    text = lib.write_persist("Smith - 2020").replace("<!-- PERSIST:BEGIN -->\n", "").replace("<!-- PERSIST:END -->\n", "")
    note.write_text(text)
    lib.add("AAAA0001", "Ann Smith", 2020, core="Changed.")
    assert lib.run() == 0
    after = note.read_text()
    assert after.count("## Notes") == 1 and "PERSIST:BEGIN" not in after and PERSIST in after


def test_related_block_pasted_inside_notes_is_refused():
    body = ("<!-- MACHINE:BEGIN id=head -->\nh\n<!-- MACHINE:END id=head -->\n"
            "<!-- MACHINE:BEGIN id=related -->\nmine\n<!-- MACHINE:END id=related -->\n"
            "<!-- MACHINE:BEGIN id=tail -->\nt\n<!-- MACHINE:END id=tail -->\n")
    with pytest.raises(RenderError, match="order"):
        find_markers(body, Path("n.md"), ("head", "tail"), ("related",))


def test_comma_string_tags_split_into_user_tags(tmp_path):
    out = merge("tags: reading, important\n", {"type": "paper", "tags": ["paper/experimental"]}, tmp_path / "n.md")
    assert "tags:\n  - paper/experimental\n  - reading\n  - important\n" in out


def test_atomic_write_fsyncs_before_the_rename(tmp_path, monkeypatch):
    calls = []
    real_fsync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(os, "fsync", lambda fd: (calls.append("fsync"), real_fsync(fd))[1])
    monkeypatch.setattr(os, "replace", lambda a, b: (calls.append("replace"), real_replace(a, b))[1])
    assert write_if_changed(tmp_path / "n.md", "text\n")
    assert calls == ["fsync", "replace"]


@pytest.mark.parametrize("bad", ["5", "{a: 1}", "true"])
def test_hand_written_tags_that_are_not_a_list_or_text_fail_naming_the_note(tmp_path, bad):
    with pytest.raises(RenderError, match=r"n\.md.*tags"):
        merge(f"tags: {bad}\n", {"type": "paper", "tags": ["paper/experimental"]}, tmp_path / "n.md")
