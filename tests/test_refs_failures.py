"""Reference resolution under failures: outages count toward the stop only when nothing else answered in
between, and the caches are closed when the state store cannot be opened. Fakes only."""

import sqlite3
from pathlib import Path
from typing import List

import pytest

from zotwise.ingest import state as st
from zotwise.refs import run as run_mod
from zotwise.refs.client import NetworkError
from zotwise.refs.run import Clients, resolve

from refs_fakes import FakeCrossref, FakeOpenAlex
from test_refs_resolve import T0, _paper, make_env


class Flaky(FakeCrossref):
    """An outage for strings starting `Down`, a plain refusal (400) for strings starting `Bad`."""

    def __init__(self) -> None:
        super().__init__()
        self.asked: List[str] = []

    def get(self, url, params):
        text = params.get("query.bibliographic") or ""
        self.asked.append(text)
        if text.startswith("Down"):
            raise NetworkError("HTTP 503 from crossref")
        if text.startswith("Bad"):
            raise NetworkError("HTTP 400 from crossref", outage=False, status=400)
        return super().get(url, params)


def test_outages_split_by_other_failures_are_not_back_to_back(tmp_path: Path):
    cfg, out = make_env(tmp_path)
    texts = [f"{kind}{n}, A. Title {n}. J. X 2001, 1, {n}." for n in range(3) for kind in ("Down", "Bad")]
    _paper(out, "P1", *[(t, "background") for t in texts])
    cr = Flaky()
    summary = resolve(cfg, [], [out / "P1.json"], Clients(cr, FakeOpenAlex()), now=T0)
    # Three outages, each followed by a refusal Crossref did answer: never three in a row, so no stop.
    assert summary.crossref.stopped is None and summary.crossref.failed == 6
    assert len([t for t in cr.asked if t.startswith(("Down", "Bad"))]) == 6


def test_back_to_back_outages_still_stop(tmp_path: Path):
    cfg, out = make_env(tmp_path)
    texts = [f"Down{n}, A. Title {n}. J. X 2001, 1, {n}." for n in range(4)]
    _paper(out, "P1", *[(t, "background") for t in texts])
    summary = resolve(cfg, [], [out / "P1.json"], Clients(Flaky(), FakeOpenAlex()), now=T0)
    assert summary.crossref.stopped and "3 failed requests" in summary.crossref.stopped


def test_the_caches_are_closed_when_the_state_store_will_not_open(tmp_path: Path, monkeypatch):
    cfg, out = make_env(tmp_path)
    opened: List[sqlite3.Connection] = []
    real = run_mod.open_cache

    def tracking(path, schema, table):
        conn = real(path, schema, table)
        opened.append(conn)
        return conn

    def refuse(path):
        raise sqlite3.OperationalError("unable to open database file")

    monkeypatch.setattr(run_mod, "open_cache", tracking)
    monkeypatch.setattr(st, "connect", refuse)
    with pytest.raises(sqlite3.OperationalError):
        resolve(cfg, [], [], Clients(FakeCrossref(), FakeOpenAlex()), now=T0)
    assert len(opened) == 2
    for conn in opened:
        with pytest.raises(sqlite3.ProgrammingError):   # a closed connection refuses every statement
            conn.execute("SELECT 1")
