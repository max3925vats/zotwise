"""A Markdown draft's record (its own skill_version 0.1.0) renders by `source.schema_version`, the
paper-extract schema the drafts copy. Records without the key render as before."""

import json
from pathlib import Path
from typing import Dict

import pytest

from zotwise.render.errors import RenderError
from zotwise.render.fields import record_version
from zotwise.render.hubs import pass_c
from zotwise.render.passes import INDEX_NAME, _load_yaml, load_notenames, pass_a, render_notes

from ingest_fakes import FIXTURE_060

KEY = "TEST0103"


def _fixture(**source: str) -> Dict:
    record = json.loads(FIXTURE_060.read_text())
    record["source"].update(source)
    record["source"]["item_key"] = KEY
    return record


def _render(root: Path, record: Dict) -> Dict[str, str]:
    """Every note and hub the record renders to, by path relative to the vault."""
    corpus, index, vault = root / "corpus", root / "index", root / "vault"
    corpus.mkdir(parents=True)
    (corpus / f"{KEY}.json").write_text(json.dumps(record))
    pass_a(corpus, index, None, {})
    assert not render_notes(corpus, vault, index, {}).failed
    assert pass_c(corpus, vault, _load_yaml(index / INDEX_NAME), load_notenames(index)).failed == []
    return {p.relative_to(vault).as_posix(): p.read_text() for p in sorted(vault.rglob("*.md"))}


def _without_version_line(text: str) -> str:
    # Frontmatter skill_version shows the record's own version (0.1.0 for a draft), which is true, and extraction_sha256
    # is the hash of the JSON file, which differs by the two source keys; everything else must match.
    return "\n".join(line for line in text.splitlines() if not line.startswith(("skill_version:", "extraction_sha256:")))


def test_a_draft_record_renders_like_the_schema_it_copies(tmp_path):
    marked = _render(tmp_path / "a", _fixture(skill_version="0.6.1"))
    draft = _render(tmp_path / "b", _fixture(skill_version="0.1.0", schema_version="0.6.1"))
    assert marked.keys() == draft.keys() and marked
    for path in marked:
        assert _without_version_line(marked[path]) == _without_version_line(draft[path]), path
    note = next(v for k, v in draft.items() if "skill_version:" in v)
    assert "skill_version: 0.1.0" in note


def test_record_version_reads_schema_version_first():
    assert record_version({"source": {"skill_version": "0.1.0", "schema_version": "0.6.1"}}) == (0, 6, 1)
    assert record_version({"source": {"skill_version": "0.5.2"}}) == (0, 5, 2)


def test_a_record_with_neither_key_keeps_todays_error():
    with pytest.raises(RenderError, match=r"unparseable source\.skill_version ''"):
        record_version({"source": {}})
    with pytest.raises(RenderError, match=r"unparseable source\.schema_version 'x'"):
        record_version({"source": {"skill_version": "0.6.1", "schema_version": "x"}})
