"""A change to the bytes a note or hub is rendered to must raise RENDER_FORMAT_VERSION in the same commit: the
render fingerprint covers it, and without the bump the next ingest would not re-render the library. This renders
one fixture note and its hubs and pins their digest beside the version number."""

import hashlib
import shutil
from pathlib import Path

from zotwise.render.concepts import ConceptIndex
from zotwise.render.format_version import RENDER_FORMAT_VERSION
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_notes

from conftest import zotero_item

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "Quillfeather_et_al-2003.json"
KEY = "TEST0101"
SNAPSHOT = {KEY: zotero_item(KEY, "Salt expulsion at small and large ligand clusters",
                             [("Odile", "Quillfeather"), ("Bertram", "Haskovane"), ("Inge M.", "Morrowcliff")], 2003)}

# Every digest this fixture has rendered to, by the format version it was taken at; the newest is today's. A new
# digest goes in under a new version, never under one already listed: changing the digest alone hides a missing bump.
# The list starts at 17, when the fixture took in the note filename rule and a map line.
HISTORY = {
    17: "da21e26488209202c88424f0b479fc2632a64b4aa0e85291c5ee4ba443e41563",
}
GOLDEN_VERSION = max(HISTORY)
GOLDEN_DIGEST = HISTORY[GOLDEN_VERSION]


def _digest(tmp_path: Path) -> str:
    """The note as pass B names and writes it (the note filename rule is part of the format), and every hub with a
    concept map line on the first, through pass C."""
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(FIXTURE, corpus / f"{KEY}.json")
    vault, index_dir = tmp_path / "vault", tmp_path / "index"
    pass_a(corpus, index_dir, None, SNAPSHOT)
    entries = _load_yaml(index_dir / INDEX_NAME)
    assert not render_notes(corpus, vault, index_dir, SNAPSHOT).failed
    first = ConceptIndex(entries).concept_key(sorted(e["canonical"] for e in entries)[0])
    pass_c(corpus, vault, entries, load_notenames(index_dir), SNAPSHOT,
           map_lines={first: "Map: [[Concept map]] > Salt and ligands"})
    assert any("Salt and ligands" in p.read_text() for p in vault.rglob("*.md")), "the map line did not render"
    h = hashlib.sha256()
    for path in sorted(vault.rglob("*.md")):
        h.update(path.relative_to(vault).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def test_each_listed_version_has_its_own_digest() -> None:
    assert len(set(HISTORY.values())) == len(HISTORY), "two versions list one digest"
    assert sorted(HISTORY) == list(range(min(HISTORY), max(HISTORY) + 1)) or len(HISTORY) == 1, \
        "a version was skipped: each bump is by one"


def test_the_rendered_bytes_and_the_format_version_move_together(tmp_path: Path) -> None:
    digest = _digest(tmp_path)
    assert (RENDER_FORMAT_VERSION, digest) == (GOLDEN_VERSION, GOLDEN_DIGEST), (
        "Rendered notes or hubs changed, or the format version did. A change to what notes or hubs contain raises "
        "RENDER_FORMAT_VERSION by one in the same commit, so the next ingest re-renders; then add "
        f"{RENDER_FORMAT_VERSION}: {digest!r} to HISTORY here, under the new version. A change that leaves every "
        "rendered byte alone raises nothing.")
