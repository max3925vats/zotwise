"""Configured vault folders and their guards, with the fake Zotero API and extractor."""

import dataclasses
import io
from pathlib import Path, PurePosixPath

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients
from zotwise.render.errors import RenderError
from zotwise.render.paths import VaultLayout, check_paths

from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _layout(paper: str, hub: str, briefing: str) -> VaultLayout:
    return VaultLayout(PurePosixPath(paper), PurePosixPath(hub), PurePosixPath(briefing))


def _run(cfg, z, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _tree(root: Path):
    """Every file under root with its bytes and modification time."""
    return {p.relative_to(root).as_posix(): (p.read_bytes(), p.stat().st_mtime_ns)
            for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1")
    return tmp_path, z, config(tmp_path)


def test_notes_and_hubs_go_to_the_configured_folders(env):
    tmp, z, cfg = env
    cfg = dataclasses.replace(cfg, layout=_layout("Papers", "Hubs", "Briefing"))
    code, text = _run(cfg, z)
    assert code == 0
    note = next((cfg.vault_root / "Papers").glob("*.md")).read_text()
    hubs = list((cfg.vault_root / "Hubs").rglob("*.md"))     # one paper each: in Hubs/Sparse
    assert hubs and "[[Hubs/" in note and "[[Papers/" in hubs[0].read_text()
    assert not (cfg.vault_root / "Literature").exists()


def test_briefing_folder_never_written_whatever_it_is_set_to(env):
    tmp, z, cfg = env
    briefing = cfg.vault_root / "My Briefing"
    briefing.mkdir()
    # A briefing note named like a hub the fixture produces: pass C links to it, never opens it.
    (briefing / "Mixed-mode chromatography.md").write_text("mine\n")
    (briefing / "Other.md").write_text("---\nzotero_key: K1\n---\nlooks like a paper note\n")
    before = _tree(briefing)
    cfg = dataclasses.replace(cfg, layout=_layout("Literature/Extractions", "Literature/Hubs", "My Briefing"))
    code, _ = _run(cfg, z)
    assert code == 0 and _tree(briefing) == before


def test_renamed_paper_dir_stops_the_run_before_writing(env, capsys):
    tmp, z, cfg = env
    assert _run(cfg, z)[0] == 0
    vault = cfg.vault_root
    before = _tree(vault)
    moved = dataclasses.replace(cfg, layout=_layout("Papers", "Literature/Connections/Concepts", "Concepts"))
    z.item("K2")
    capsys.readouterr()
    # Output to the process's own streams, so the stream the error goes to is the one asserted.
    code = run_ingest(moved, Options(), fetch=z, extractor=FakeExtractor(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    got = capsys.readouterr()
    assert code == 1 and "paper_dir" in got.err and "move the folder first, in Obsidian" in got.err
    assert got.out == ""
    assert not (vault / "Papers").exists() and _tree(vault) == before
    # Stopped before the queue: K2 was not extracted.
    assert not (cfg.data_dir / "out" / CURRENT / "K2.json").exists()


def test_renamed_hub_dir_stops_the_render(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Literature" / "Connections" / "Concepts").mkdir(parents=True)
    (vault / "Literature" / "Connections" / "Concepts" / "SEC.md").write_text("---\ntype: paper-concept\n---\n")
    with pytest.raises(RenderError, match="hub_dir .* does not exist, but the vault holds hubs elsewhere"):
        check_paths(vault, _layout("Literature/Extractions", "Hubs", "Concepts"))


def test_a_new_vault_with_no_folders_is_fine(tmp_path):
    (tmp_path / "vault").mkdir()
    check_paths(tmp_path / "vault", _layout("Papers", "Hubs", "Briefing"))


def test_hub_dir_inside_paper_dir_refused_after_resolving(tmp_path):
    vault = tmp_path / "vault"
    (vault / "Papers").mkdir(parents=True)
    # A symlink cannot hide the overlap: the hub folder resolves inside the paper folder.
    (vault / "Hubs").symlink_to(vault / "Papers" / "inner", target_is_directory=True)
    with pytest.raises(RenderError, match="overlap"):
        check_paths(vault, _layout("Papers", "Hubs", "Briefing"))


# A renamed hub_sparse_dir stops like the other folder settings.

def _hub(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("---\ntype: paper-concept\n---\n")


def _sparse_layout(sparse: str) -> VaultLayout:
    return VaultLayout(PurePosixPath("Literature/Extractions"), PurePosixPath("Literature/Connections/Concepts"),
                       PurePosixPath("Concepts"), PurePosixPath(sparse))


@pytest.mark.parametrize("old", ["Literature/Connections/Concepts/Sparse", "Literature/Connections/Sparse hubs"])
def test_renamed_hub_sparse_dir_stops_the_render(tmp_path, old):
    vault = tmp_path / "vault"
    _hub(vault / "Literature/Connections/Concepts/SEC.md")
    _hub(vault / old / "Rare thing.md")
    with pytest.raises(RenderError, match="hub_sparse_dir .* does not exist, but hubs sit in another folder .*"
                                          "move the folder first, in Obsidian"):
        check_paths(vault, _sparse_layout("Literature/Connections/Concepts/Few"))


def test_hub_sparse_dir_not_yet_created_is_fine(tmp_path):
    # The first render after sparse hubs arrived: every hub in hub_dir, the subfolder still to be made;
    # orphans and briefing notes are not a renamed folder.
    vault = tmp_path / "vault"
    _hub(vault / "Literature/Connections/Concepts/SEC.md")
    _hub(vault / "Literature/Connections/Concepts/_orphaned/Old.md")
    _hub(vault / "Concepts/Briefing.md")
    (vault / "Literature/Connections/Concepts/Notes").mkdir()
    (vault / "Literature/Connections/Concepts/Notes/mine.md").write_text("no frontmatter\n")
    check_paths(vault, _sparse_layout("Literature/Connections/Concepts/Sparse"))


def test_existing_hub_sparse_dir_is_fine(tmp_path):
    vault = tmp_path / "vault"
    _hub(vault / "Literature/Connections/Concepts/Sparse/Rare thing.md")
    check_paths(vault, _sparse_layout("Literature/Connections/Concepts/Sparse"))
