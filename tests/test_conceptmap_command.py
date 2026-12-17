"""`zotwise map` command paths (what each action reads, the order of its output lines), naming replies that miss\na key, and saving a map that still asks for a merge."""

import io
import json
import logging
from dataclasses import replace

import pytest

from zotwise.conceptmap import command, store
from zotwise.conceptmap.grouping import group_hubs
from zotwise.conceptmap.inputs import read_inputs
from zotwise.conceptmap.model import MapError
from zotwise.conceptmap.naming import check_reply
from zotwise.conceptmap.place import fold_in
from zotwise.config import Config

from map_fakes import make_db


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    c.data_dir.mkdir(parents=True)
    (c.vault_root / c.map_dir).mkdir(parents=True)
    monkeypatch.setattr(command, "load_config", lambda: c)
    return c


def test_regroup_reject_works_without_the_corpus_database(cfg):
    make_db(cfg.corpus_db_path)
    assert command.map_main(["build", "--no-name"], io.StringIO()) == 0
    cfg.map_proposal_path.write_text("a proposal\n", encoding="utf-8")
    cfg.corpus_db_path.unlink()
    out = io.StringIO()
    assert command.map_main(["regroup", "--reject"], out) == 0, out.getvalue()
    assert not cfg.map_proposal_path.exists()


def test_build_prints_its_result_line_after_the_map_notes(cfg, caplog):
    # The result line is the one --quiet keeps, so it must come once the notes are written, not before.
    make_db(cfg.corpus_db_path)
    out = io.StringIO()
    with caplog.at_level(logging.INFO):
        assert command.map_main(["build", "--no-name"], out) == 0, out.getvalue()
    lines = [m for m in caplog.messages if m.startswith(("Map notes:", "done: "))]
    assert lines[0].startswith("Map notes:") and lines[-1].startswith("done: "), lines


def test_build_without_claude_still_builds_the_map_then_exits_2(cfg, monkeypatch, capsys, caplog):
    # Naming needs `claude`; the build and its notes do not, so they are kept and only the exit says it was cut short.
    import sys
    make_db(cfg.corpus_db_path)
    monkeypatch.setattr(command.shutil, "which", lambda name: None)
    with caplog.at_level(logging.INFO):
        assert command.map_main(["build"], sys.stdout) == 2
    got = capsys.readouterr()
    assert "left unnamed" in got.err and "left unnamed" not in got.out
    assert cfg.map_path.exists()
    # The notes too, and the run's result line after them.
    assert list((cfg.vault_root / cfg.map_dir).rglob("*.md")), "no map note written"
    lines = [m for m in caplog.messages if m.startswith(("Map notes:", "done: "))]
    assert lines and lines[0].startswith("Map notes:") and lines[-1].startswith("done: "), lines


@pytest.fixture
def inputs(tmp_path):
    return read_inputs(make_db(tmp_path / "corpus.sqlite"), 3)


@pytest.mark.parametrize("dropped", ["description", "area", "name"])
def test_a_naming_reply_missing_a_key_is_refused_naming_the_key(inputs, dropped):
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    rows = [{"id": g.id, "name": f"Group {i}", "description": "A group.", "area": "other"}
            for i, g in enumerate(cmap.groups)]
    del rows[0][dropped]
    with pytest.raises(MapError, match=f"missing {dropped}"):
        check_reply(json.dumps({"groups": rows, "placements": []}), cmap.groups, {a.id for a in cmap.areas}, (),
                    {g.id for g in cmap.groups})


def test_saving_a_map_with_merge_into_set_writes_a_file_that_loads(inputs, tmp_path):
    # A map read with `parse` (not `load`) still carries merge_into; the file never stores it, so save drops it.
    path = tmp_path / "concept_map.yaml"
    cmap = fold_in(None, group_hubs(inputs), inputs)[0]
    a, b = cmap.groups[0], cmap.groups[1]
    asked = replace(cmap, groups=(replace(a, merge_into=b.id), *cmap.groups[1:]))
    store.save(path, asked)
    assert "merge_into" not in path.read_text().split("\ngroups:", 1)[1]
    assert store.load(path).group(a.id) is not None
