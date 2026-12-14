"""Every command that starts a `claude` session exits 2 when the `claude` command is not on the PATH, as ingest,
summaries and equations do: "Zotero or claude unreachable" in every command, never an error (1) or done (0)."""

import io
from pathlib import Path

import pytest

from zotwise.ask.eval_run import Options, run_eval
from zotwise.conceptmap import command as map_command
from zotwise.config import Config
from zotwise.consolidate.run import run_consolidate

from consolidate_fakes import library
from test_ask_eval_run import MONDAY, _scripts, cfg  # noqa: F401


@pytest.fixture(autouse=True)
def no_claude(monkeypatch):
    import shutil
    real = shutil.which
    monkeypatch.setattr(shutil, "which", lambda name, *a, **k: None if name == "claude" else real(name, *a, **k))


def test_consolidate_exits_2(tmp_path: Path):
    lib, _, skill = library(tmp_path)
    out = io.StringIO()
    assert run_consolidate(lib, out=out, skill_dir=skill, verbose=False) == 2, out.getvalue()
    assert "claude" in out.getvalue()


def test_ask_eval_exits_2(cfg):  # noqa: F811
    out = io.StringIO()
    assert run_eval(cfg, Options(name="t1"), out, now=lambda: MONDAY, verbose=False) == 2, out.getvalue()
    assert "claude" in out.getvalue()


def test_map_name_exits_2(tmp_path: Path, monkeypatch):
    c = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    monkeypatch.setattr(map_command, "load_config", lambda: c)
    out = io.StringIO()
    assert map_command.map_main(["name"], out) == 2, out.getvalue()
    assert "claude" in out.getvalue()
