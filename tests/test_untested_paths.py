"""Production paths a code audit found untested, where they touch a fix."""

import dataclasses
import io
import logging
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

from zotwise.ingest import driver
from zotwise.ingest.driver import Options, run_ingest
from zotwise.net import http as client_mod
from zotwise.refs.client import NetworkError, crossref_client
from zotwise.refs.run import Clients
from zotwise.related.step import run_step
from zotwise.render.note_io import ParsedNote, find_markers, splice

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

MAILTO = "someone@example.com"


def test_persist_zone_is_created_once_when_absent_and_nothing_is_outside_the_blocks():
    body = ("\n<!-- MACHINE:BEGIN id=head -->\nh\n<!-- MACHINE:END id=head -->\n\n"
            "<!-- MACHINE:BEGIN id=tail -->\nt\n<!-- MACHINE:END id=tail -->\n")
    parsed = ParsedNote("type: paper\n", body, find_markers(body, Path("n.md")))
    out = splice(parsed, "type: paper\n", {"head": "h2", "tail": "t2"}, Path("n.md"))
    assert out.count("<!-- PERSIST:BEGIN -->\n## Notes\n\n## Verification\n\n<!-- PERSIST:END -->") == 1
    assert out.index("MACHINE:END id=head") < out.index("PERSIST:BEGIN") < out.index("MACHINE:BEGIN id=tail")


def test_the_lock_is_released_when_the_run_raises(tmp_path, monkeypatch):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    z.item("K1")
    (tmp_path / "vault").mkdir()
    cfg = config(tmp_path)

    def boom(*args, **kwargs):
        raise RuntimeError("render blew up")

    monkeypatch.setattr(driver, "render_corpus", boom)
    with pytest.raises(RuntimeError):
        run_ingest(cfg, Options(), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                   refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    assert not (cfg.data_dir / "library.lock").exists()
    assert (cfg.data_dir / "run_log.jsonl").read_text().splitlines()[-1].count('"outcome": "error"') == 1


@pytest.mark.parametrize("answer", [500, 400, 429])
def test_the_mailto_stays_out_of_errors_and_logs(monkeypatch, caplog, answer):
    def urlopen(request, timeout):
        sent = urllib.parse.unquote(request.full_url) + str(request.headers)
        assert MAILTO in sent                                 # it is sent, as the spec says
        raise urllib.error.HTTPError(request.full_url, answer, "x", {"Retry-After": "9999"}, None)

    monkeypatch.setattr(client_mod.urllib.request, "urlopen", urlopen)
    # OpenAlex no longer gets the address: only Crossref is checked here.
    for make in (crossref_client,):
        client = make(MAILTO)
        client.sleep = lambda s: None
        with caplog.at_level(logging.DEBUG), pytest.raises(NetworkError) as err:
            client.get("https://api.openalex.org/works", {"filter": "doi:10.1/x"})
        for form in (MAILTO, urllib.parse.quote(MAILTO)):
            assert form not in str(err.value) and form not in caplog.text


def test_the_hf_token_stays_out_of_embedding_lines_and_logs(tmp_path, caplog):
    cfg = dataclasses.replace(config(tmp_path), embedding_model="BAAI/bge-base-en-v1.5", embedding_revision="r",
                              hf_token="hf_SECRET_TOKEN")
    out = tmp_path / "data" / "out" / "0.6.0"
    out.mkdir(parents=True)
    (out / "K1.json").write_text('{"bib": {"title": "T"}, "core_finding": "x"}')

    def factory(model, revision, token):
        raise OSError(f"401 Unauthorized for token {token}")

    with caplog.at_level(logging.DEBUG):
        lines = run_step(cfg, [out / "K1.json"], {}, factory)
    assert lines == ["FAILED: OSError"] and "hf_SECRET_TOKEN" not in caplog.text


def test_persist_zone_is_created_in_a_note_with_crlf_line_endings():
    body = ("\r\n<!-- MACHINE:BEGIN id=head -->\r\nh\r\n<!-- MACHINE:END id=head -->\r\n\r\n"
            "<!-- MACHINE:BEGIN id=tail -->\r\nt\r\n<!-- MACHINE:END id=tail -->\r\n")
    parsed = ParsedNote("type: paper\n", body, find_markers(body, Path("n.md")))
    out = splice(parsed, "type: paper\n", {"head": "h2", "tail": "t2"}, Path("n.md"))
    assert out.count("<!-- PERSIST:BEGIN -->") == 1
    assert out.index("MACHINE:END id=head") < out.index("PERSIST:BEGIN") < out.index("MACHINE:BEGIN id=tail")
