"""A JSON the renderer would refuse is failed at classification.

The real case: TEST0002's JSON from the claude-opus-5 fallback carried key_citations.evidence_location,
was recorded as extracted, and failed every render after it. No test runs claude.
"""

import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import FAILED
from zotwise.refs.run import Clients
from zotwise.render.errors import RenderError
from zotwise.render.passes import check_record

from refs_fakes import FakeCrossref, FakeOpenAlex
from ingest_fakes import CURRENT, FIXTURE_OPUS5, FakeExtractor, FakeZotero, config

FIELD = "key_citations.evidence_location"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _run(env, extractor, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor, out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _rows(cfg):
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM extractions ORDER BY id").fetchall()


def _invalid(cfg, key):
    folder = cfg.data_dir / "out" / CURRENT / "_invalid"
    return sorted(folder.glob(f"{key}.*.json")) if folder.exists() else []


def test_renderer_check_names_the_field_in_the_real_case():
    with pytest.raises(RenderError, match=FIELD):
        check_record(json.loads(FIXTURE_OPUS5.read_text()), "TEST0002")


@pytest.mark.parametrize("mode", ["extra_field", "opus5_fallback"])
def test_refused_json_is_failed_and_set_aside(env, mode):
    # opus5_fallback would otherwise be a model mismatch, kept and never re-run: the check comes first.
    tmp, z, cfg = env
    z.item("K1")
    code, text = _run(env, FakeExtractor({"K1": mode}))
    row = _rows(cfg)[-1]
    assert code == 0 and row["outcome"] == FAILED and FIELD in row["reason"]
    assert not (cfg.data_dir / "out" / CURRENT / "K1.json").exists() and len(_invalid(cfg, "K1")) == 1
    assert FIELD in text


def test_refused_json_on_rerun_keeps_the_previous_json(env):
    tmp, z, cfg = env
    z.item("K1")
    _run(env, FakeExtractor())
    kept = (cfg.data_dir / "out" / CURRENT / "K1.json").read_bytes()
    code, text = _run(env, FakeExtractor({"K1": "extra_field"}), rerun=["K1"], limit=1)
    assert _rows(cfg)[-1]["outcome"] == FAILED and FIELD in _rows(cfg)[-1]["reason"]
    assert (cfg.data_dir / "out" / CURRENT / "K1.json").read_bytes() == kept and len(_invalid(cfg, "K1")) == 1

