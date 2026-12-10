"""`--no-render`: store everything, skip the re-render at the end,
and leave the render fingerprint as it was so the next ingest or `zotwise all` still owes the render.
Fake sessions only. No test runs claude."""

import io
import json
from pathlib import Path

import pytest

from zotwise.ingest import extract as extract_mod
from zotwise.ingest import state as st
from zotwise.ingest.driver import RENDERED
from zotwise.summaries import inputs as inputs_mod
from zotwise.summaries.command import summaries_main
from zotwise.summaries.run import EXIT_OK, SummaryOptions, run_summaries
from zotwise.summaries.store import read_current

from summaries_fakes import FakeSummarize, library


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(inputs_mod, "BATCH_MAX", 6)
    return library(tmp_path)


def _fingerprint(cfg) -> str:
    conn = st.connect(cfg.state_path)
    try:
        return st.get_meta(conn, RENDERED)
    finally:
        conn.close()


def _run(cfg, skill, **opts):
    out = io.StringIO()
    code = run_summaries(cfg, SummaryOptions(limit=6, **opts), extractor=FakeSummarize(data_dir=cfg.data_dir),
                         out=out, skill_dir=skill, verbose=True)
    logged = json.loads((cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1])
    return code, out.getvalue(), logged


def test_no_render_stores_the_text_and_skips_the_render(env, monkeypatch):
    cfg, z, skill = env
    before = _fingerprint(cfg)
    called = []
    monkeypatch.setattr("zotwise.summaries.run.render_after", lambda c: called.append(c) or {})
    code, text, logged = _run(cfg, skill, no_render=True)
    assert code == EXIT_OK and called == []
    assert read_current(cfg.summaries_path).keys()          # the text is stored as without the flag
    assert _fingerprint(cfg) == before                       # the next ingest or `zotwise all` owes the render
    assert "Render: skipped (--no-render); `zotwise all` renders the stored text" in text
    assert logged["render_skipped"] is True and logged["summaries"] > 0
    full = (cfg.data_dir / "logs" / "runs")
    assert any("Render: skipped (--no-render)" in p.read_text() for p in full.glob("*.log"))


def test_without_the_flag_the_render_runs_as_before(env):
    cfg, z, skill = env
    before = _fingerprint(cfg)
    code, text, logged = _run(cfg, skill)
    assert code == EXIT_OK and "Render: hubs written" in text and "skipped (--no-render)" not in text
    assert logged["render_skipped"] is False
    # The new text is in the store the fingerprint covers, so the recorded fingerprint moves.
    assert _fingerprint(cfg) != before


def test_the_flag_reaches_the_run_and_parse_only_accepts_it(monkeypatch):
    seen = {}
    monkeypatch.setattr("zotwise.summaries.command.load_config", lambda: "cfg")

    def fake_run(cfg, opts, out=None):
        seen["opts"] = opts
        return 0
    monkeypatch.setattr("zotwise.summaries.command.run_summaries", fake_run)
    assert summaries_main(["--no-render", "--limit", "5"], out=io.StringIO()) == 0
    assert seen["opts"].no_render is True
    seen.clear()
    summaries_main(["--limit", "5"], out=io.StringIO())
    assert seen["opts"].no_render is False
    # auto_run.sh checks its zotwise arguments this way before anything runs.
    seen.clear()
    assert summaries_main(["--no-render", "--split-refused", "--limit", "1", "--parse-only"],
                          out=io.StringIO()) == 0
    assert seen == {}
