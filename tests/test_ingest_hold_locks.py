"""`ingest clear-hold` and `ingest release` write state.sqlite under the library lock, waiting for
it as a scheduled run does, the waiting line naming the holder."""

import io
import json
import os
from pathlib import Path

import pytest

from zotwise import lock as lock_mod
from zotwise.config import Config
from zotwise.ingest import command
from zotwise.ingest import state as st
from zotwise.lock import LIBRARY_LOCK, history_path


@pytest.fixture()
def cfg(tmp_path: Path) -> Config:
    cfg = Config(vault_root=tmp_path / "vault", data_dir=tmp_path / "data")
    cfg.data_dir.mkdir(parents=True)
    st.connect(cfg.data_dir / "state.sqlite").close()
    return cfg


def _holders(cfg: Config):
    lines = [json.loads(x) for x in history_path(cfg.data_dir).read_text().splitlines()]
    return [(x["holder"], x["event"]) for x in lines]


@pytest.mark.parametrize("name, run", [("ingest clear-hold", command._clear_hold), ("ingest release", command._release)])
def test_each_takes_and_releases_the_library_lock(cfg, name, run):
    out = io.StringIO()
    assert run(cfg, ["K1"], out) == 0 and "Released: none" in out.getvalue()
    assert _holders(cfg) == [(name, "take"), (name, "release")]
    assert not (cfg.data_dir / LIBRARY_LOCK).exists()


@pytest.mark.parametrize("run", [command._clear_hold, command._release])
def test_each_waits_for_a_held_lock_naming_the_holder(cfg, run, monkeypatch):
    held = cfg.data_dir / LIBRARY_LOCK
    held.write_text(f"pid {os.getppid()} ingest run 20261130T000000Z\n")     # a live process other than this one
    waits = []

    def sleep(seconds: float) -> None:
        waits.append(seconds)
        held.unlink()       # the run ends while this waits

    monkeypatch.setattr(lock_mod.time, "sleep", sleep)
    out = io.StringIO()
    assert run(cfg, ["K1"], out) == 0
    text = out.getvalue()
    assert f"the library lock is held by pid {os.getppid()} ingest run 20261130T000000Z; waited 0 of 120 minutes" in text
    assert "Released: none" in text and waits == [600]
