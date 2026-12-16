"""A change to the bytes a note or hub is rendered to must raise RENDER_FORMAT_VERSION in the same commit: the
render fingerprint covers it, and without the bump the next ingest would not re-render the library. This renders
one fixture note and its hubs and pins their digest beside the version number."""

import hashlib
import shutil
from pathlib import Path

from zotwise.render.concepts import ConceptIndex
from zotwise.render.format_version import RENDER_FORMAT_VERSION
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_one

from conftest import zotero_item

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "Quillfeather_et_al-2003.json"
KEY = "TEST0101"
SNAPSHOT = {KEY: zotero_item(KEY, "Salt expulsion at small and large ligand clusters",
                             [("Odile", "Quillfeather"), ("Bertram", "Haskovane"), ("Inge M.", "Morrowcliff")], 2003)}

# The version the digest was taken at, and the digest of the note and every hub, files in name order.
GOLDEN_VERSION = 17
GOLDEN_DIGEST = "ae3416379b937b56322250a5f02b655f1e377d56cc473336ebdd4128f6fca6f9"


def _digest(tmp_path: Path) -> str:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    shutil.copy(FIXTURE, corpus / f"{KEY}.json")
    vault, index_dir = tmp_path / "vault", tmp_path / "index"
    pass_a(corpus, index_dir, None, SNAPSHOT)
    entries = _load_yaml(index_dir / INDEX_NAME)
    render_one(corpus / f"{KEY}.json", vault / "Literature" / "Extractions" / "note.md",
               ConceptIndex(entries), SNAPSHOT)
    pass_c(corpus, vault, entries, load_notenames(index_dir), SNAPSHOT)
    h = hashlib.sha256()
    for path in sorted(vault.rglob("*.md")):
        h.update(path.relative_to(vault).as_posix().encode() + b"\0" + path.read_bytes() + b"\0")
    return h.hexdigest()


def test_the_rendered_bytes_and_the_format_version_move_together(tmp_path: Path) -> None:
    digest = _digest(tmp_path)
    assert (RENDER_FORMAT_VERSION, digest) == (GOLDEN_VERSION, GOLDEN_DIGEST), (
        "Rendered notes or hubs changed, or the format version did. A change to what notes or hubs contain raises "
        "RENDER_FORMAT_VERSION by one in the same commit, so the next ingest re-renders; then set GOLDEN_VERSION "
        f"and GOLDEN_DIGEST here to ({RENDER_FORMAT_VERSION}, {digest!r}). A change that leaves every rendered "
        "byte alone raises nothing.")
