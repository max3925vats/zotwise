"""Ingest's Batch API route with a fake Batch client, for every input, and the fallback after a
usage limit. No test reaches the network or reads the Keychain."""

import io
import itertools
import json
import sqlite3

import pytest

from zotwise.ingest import api_route
from zotwise.ingest import extract as extract_mod
from zotwise.ingest import input_items
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.input_modes import MD_SKILLS_SCHEMA
from zotwise.ingest.page_choice import PageChoice
from zotwise.refs.run import Clients

from ingest_fakes import FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from test_experiment_api import FakeClient
from test_experiment_inputs import _pdf
from test_ingest_inputs import _markdown, _skill, _with

VERSION = "0.6.1"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", pdf=_pdf(4))
    z.item("K2", pdf=_pdf(2))
    _markdown(z, "K1")          # K2 has no Markdown
    return tmp_path, z, config(tmp_path)


def _api(client, cap=50.0, hours=6.0):
    tick = itertools.count(step=3600)        # each poll is an hour later, so a batch that never ends gives up
    return api_route.ApiRun(cap=cap, max_wait_hours=hours, client=client, sleep=lambda s: None,
                            clock=lambda: float(next(tick)))


def _ingest(cfg, z, api=None, extractor=None, **opts):
    out = io.StringIO()
    code = run_ingest(cfg, Options(limit=2, **opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), api=api)
    return code, out.getvalue()


def _record(cfg, key):
    return json.loads((cfg.out_dir / VERSION / f"{key}.json").read_text())


def _run_line(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]


def _rows(cfg):
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    try:
        return dict(conn.execute("SELECT item_key, outcome FROM extractions").fetchall())
    finally:
        conn.close()


def _sent(client):
    return {r["custom_id"]: r["params"] for batch in client.messages.batches.created for r in batch}


def test_pdf_route_sends_the_repaired_pdf_and_marks_the_record(env):
    tmp, z, cfg = env
    client = FakeClient()
    code, text = _ingest(cfg, z, _api(client), route="batch_api")
    assert code == 0, text
    sent = _sent(client)
    assert sorted(sent) == ["K1", "K2"] and len(client.messages.batches.created) == 1
    content = sent["K1"]["messages"][0]["content"]
    assert content[0]["type"] == "document" and "item_key=K1" in content[-1]["text"]
    assert "tools" not in sent["K1"] and "fallbacks" not in sent["K1"]
    rec = _record(cfg, "K1")
    assert rec["source"]["route"] == "batch_api" and rec["source"]["page_coverage"] == api_route.NO_COVERAGE
    assert "input" not in rec["source"]
    assert _rows(cfg) == {"K1": "ok", "K2": "ok"}
    line = _run_line(cfg)
    assert line["route"] == "batch_api" and line["batch_submitted"] == "msgbatch_1" and line["batches_open"] == []
    assert (cfg.data_dir / "ingest_batches.jsonl").exists() and not (cfg.data_dir / "library.lock").exists()
    assert "Route: batch_api; 2 requests" in text


def test_the_default_route_writes_no_route_field(env):
    tmp, z, cfg = env
    code, text = _ingest(cfg, z)
    assert code == 0 and "route" not in _record(cfg, "K1")["source"] and "route" not in _run_line(cfg)


def test_md_sends_the_markdown_and_falls_back_to_pdf_per_item(env):
    tmp, z, cfg = env
    md = _skill(tmp, "md-paper-extract")
    # A line only the md skill has, so the system prompt shows which skill each request carries.
    (md / "SKILL.md").write_text((md / "SKILL.md").read_text() + "\nOnly the md skill says this.\n")
    client = FakeClient()
    code, text = _ingest(_with(cfg, extract_input="md", extract_md_skill_dir=md), z, _api(client), route="batch_api")
    assert code == 0, text
    sent = _sent(client)
    assert sent["K1"]["messages"][0]["content"][0]["type"] == "text"           # the Markdown, no PDF
    assert "Only the md skill says this." in sent["K1"]["system"][0]["text"]
    assert "Only the md skill says this." not in sent["K2"]["system"][0]["text"]
    assert sent["K2"]["messages"][0]["content"][0]["type"] == "document"       # no Markdown: extracted as pdf
    k1, k2 = _record(cfg, "K1"), _record(cfg, "K2")
    assert k1["source"]["input"] == "md" and k1["source"]["schema_version"] == MD_SKILLS_SCHEMA
    assert k2["source"]["input"] == "pdf" and k2["source"]["route"] == "batch_api"


def test_mixed_sends_the_markdown_and_the_chosen_pages(env, monkeypatch):
    tmp, z, cfg = env
    mixed = _skill(tmp, "paper-extract-mixed")
    monkeypatch.setattr(input_items, "choose_pages", lambda data, a, b: PageChoice((3, 4), 4, 0, None))
    client = FakeClient()
    code, text = _ingest(_with(cfg, extract_input="mixed", extract_mixed_skill_dir=mixed), z, _api(client),
                         route="batch_api", items=["K1"])
    assert code == 0, text
    content = _sent(client)["K1"]["messages"][0]["content"]
    assert [b["type"] for b in content] == ["text", "document", "text"] and "pages_attached=3,4" in content[-1]["text"]
    rec = _record(cfg, "K1")
    assert rec["source"]["input"] == "mixed" and rec["source"]["pages_attached"] == [3, 4]


def test_a_refusal_is_refused_on_the_model_and_a_bad_reply_fails(env):
    tmp, z, cfg = env
    code, text = _ingest(cfg, z, _api(FakeClient({"K1": "refusal", "K2": "wrong_sha"})), route="batch_api")
    assert code == 0
    assert _rows(cfg) == {"K1": "refused", "K2": "failed"}
    assert not (cfg.out_dir / VERSION / "K1.json").exists() and not (cfg.out_dir / VERSION / "K2.json").exists()
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    assert conn.execute("SELECT COUNT(*) FROM refusals WHERE item_key = 'K1'").fetchone()[0] == 1
    conn.close()


def test_papers_over_the_cap_wait_and_nothing_is_sent(env):
    tmp, z, cfg = env
    client = FakeClient()
    code, text = _ingest(cfg, z, _api(client), route="batch_api", usd_total=0.01)
    assert code == 0 and client.messages.batches.created == [] and _rows(cfg) == {}
    assert "0 fit, 2 wait for the next run" in text and sorted(_run_line(cfg)["over_cap"]) == ["K1", "K2"]


def test_an_open_batch_is_skipped_by_every_run_and_resumed_by_the_next(env):
    tmp, z, cfg = env
    open_client = FakeClient(status=["in_progress"])
    code, text = _ingest(cfg, z, _api(open_client), route="batch_api")
    assert code == 0 and _run_line(cfg)["batches_open"] == ["msgbatch_1"] and _rows(cfg) == {}
    assert "still open, collected by the next run" in text
    # A subscription run meanwhile skips both papers.
    fake = FakeExtractor()
    code, text = _ingest(cfg, z, extractor=fake)
    assert code == 0 and fake.calls == [] and _run_line(cfg)["queued"] == []
    # The next Batch API run collects the open batch (same batch id, nothing new sent).
    open_client.messages.batches.status = ["ended"]
    code, text = _ingest(cfg, z, _api(open_client), route="batch_api")
    assert code == 0 and len(open_client.messages.batches.created) == 1
    assert _rows(cfg) == {"K1": "ok", "K2": "ok"} and _run_line(cfg)["batches_open"] == []


def test_the_fallback_sends_the_rest_of_the_queue_after_a_usage_limit(env):
    tmp, z, cfg = env
    client = FakeClient()
    code, text = _ingest(_with(cfg, extract_fallback="batch_api"), z, _api(client), extractor=FakeExtractor(
        {"K2": "limit", "K1": "limit"}))
    assert code == 0, text
    assert sorted(_sent(client)) == ["K1", "K2"] and _rows(cfg) == {"K1": "ok", "K2": "ok"}
    assert _run_line(cfg)["fell_back"] == 2 and "go to the Batch API (extract_fallback)" in text


def test_a_run_that_fell_back_prints_what_the_batch_api_spent(env):
    # The run ends on the subscription route, but the papers that fell back cost money: the spend line says how much.
    tmp, z, cfg = env
    code, text = _ingest(_with(cfg, extract_fallback="batch_api"), z, _api(FakeClient()), extractor=FakeExtractor(
        {"K2": "limit", "K1": "limit"}))
    assert code == 0 and "Spent: $" in text and " cap" in text, text


def test_dry_run_prints_the_plan_and_sends_nothing(env):
    tmp, z, cfg = env
    code, text = _ingest(cfg, z, _api(FakeClient()), route="batch_api", workers=3, dry_run=True)
    assert code == 0 and "route batch_api, 3 workers" in text and "Route: batch_api; 2 requests" in text
    assert not (cfg.data_dir / "ingest_batches.jsonl").exists() and not (cfg.data_dir / "state.sqlite").exists()


def test_a_batch_another_run_collected_meanwhile_is_not_written_twice(env):
    # Review of h59: while this run polls with the lock released, another run collects and closes its batch.
    from zotwise.batch_api import BatchStore
    tmp, z, cfg = env
    client = FakeClient(status=["in_progress", "ended"])
    api = _api(client)

    def sleep(_):
        BatchStore(cfg.data_dir, "ingest").close("msgbatch_1")
    api.sleep = sleep
    code, text = _ingest(cfg, z, api, route="batch_api")
    assert code == 0 and _rows(cfg) == {} and not (cfg.out_dir / VERSION / "K1.json").exists()


def test_the_fallback_never_overrides_another_stop():
    from zotwise.ingest.driver import _usage_stopped
    from zotwise.ingest.report import RunReport
    r = RunReport(run_id="x", version="v", model="m")
    r.stopped = "a protected path changed during the session of K2; check out/x"
    assert not _usage_stopped(r)
    r.stopped = "usage or rate limit at K1: limit"
    assert _usage_stopped(r)


def test_a_usage_cap_never_falls_back_to_the_batch_api(env):
    # Only a real usage-limit rejection may send the rest to the Batch API; a stop at the task's own cap spends
    # nothing and exits 3.
    from test_usage_caps_runs import usage_log
    tmp, z, cfg = env
    usage_log(cfg.data_dir, 0.95, 0.1)
    client = FakeClient()
    code, text = _ingest(_with(cfg, extract_fallback="batch_api"), z, _api(client), extractor=FakeExtractor())
    assert code == 3, text
    assert not _sent(client) and "extract_fallback" not in text


def test_a_real_usage_limit_with_the_fallback_off_stops_and_submits_nothing(env):
    tmp, z, cfg = env
    client = FakeClient()
    code, text = _ingest(_with(cfg, extract_fallback="none"), z, _api(client), extractor=FakeExtractor(
        {"K2": "limit", "K1": "limit"}))
    assert code == 3, text
    assert not _sent(client)


def test_a_reply_whose_final_json_appeared_meanwhile_is_skipped_not_failed(env):
    # A JSON in place says nothing about the paper; failing it would count toward a hold for no fault of its own.
    tmp, z, cfg = env
    api = _api(FakeClient(status=["in_progress", "ended"]))

    def sleep(_):
        final = cfg.out_dir / VERSION / "K1.json"
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_text("{}")
    api.sleep = sleep
    code, text = _ingest(cfg, z, api, route="batch_api")
    assert code == 0, text
    assert "K1" not in _rows(cfg)
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    try:
        assert conn.execute("SELECT count(*) FROM failures WHERE item_key = 'K1'").fetchone()[0] == 0
    finally:
        conn.close()
    assert "already exists" in text


def test_dry_run_leaves_out_papers_the_attachment_gate_would_hold(env, monkeypatch):
    from zotwise.ingest import driver
    from zotwise.ingest.extract import GATE_HOLDS
    tmp, z, cfg = env
    # The run's gate holds K2 as a wrong PDF, so the plan counts and prices K1 only.
    monkeypatch.setattr(driver, "make_gate", lambda cfg, items, released=None:
                        lambda key, pdf: (GATE_HOLDS, 0.1) if key == "K2" else None)
    code, text = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True)
    assert code == 0 and "Route: batch_api; 1 requests" in text
    assert not (cfg.data_dir / "ingest_batches.jsonl").exists() and not (cfg.data_dir / "state.sqlite").exists()


def test_a_key_rejected_while_polling_stops_the_route_without_a_traceback(env):
    from zotwise.discovery.triage.apikey import REJECTED, KeyFailure
    tmp, z, cfg = env
    client = FakeClient()

    def retrieve(batch_id):
        raise KeyFailure(REJECTED)
    client.messages.batches.retrieve = retrieve
    code, text = _ingest(cfg, z, _api(client), route="batch_api")
    # 1, a stop: never 3, which the auto run would wait out as a usage stop.
    assert code == 1 and REJECTED in text
    assert _run_line(cfg).get("stopped") == REJECTED
    assert _rows(cfg) == {}
    # The submitted batch stays open, so the next run collects it and its papers are skipped meanwhile.
    from zotwise.ingest.api_route import open_keys
    assert open_keys(cfg.data_dir) == {"K1", "K2"}
    assert len(_run_line(cfg)["batches_open"]) == 1


def test_a_ctrl_c_while_polling_still_appends_the_run_line_with_the_lock_released(env):
    from zotwise.lock import LIBRARY, held_by, lock_path
    tmp, z, cfg = env
    api = _api(FakeClient(status=["in_progress"]))
    seen = []

    def sleep(_):
        seen.append(held_by(lock_path(cfg.data_dir, LIBRARY)))
        raise KeyboardInterrupt
    api.sleep = sleep
    code, text = _ingest(cfg, z, api, route="batch_api")
    assert code == 130 and seen == [None]
    # The run log is append-only and read by the weekly note and the usage line, so the line goes in even though
    # the lock was released for polling and is not waited for again.
    assert _run_line(cfg)["interrupted"] == "Ctrl-C"
    assert not lock_path(cfg.data_dir, LIBRARY).exists() or held_by(lock_path(cfg.data_dir, LIBRARY)) is None


def _costs(text):
    """(expected, at most) dollars from the route's plan line."""
    import re
    m = re.search(r"requests: expected \$([0-9.]+), at most \$([0-9.]+)", text)
    assert m, text
    return float(m.group(1)), float(m.group(2))


@pytest.mark.parametrize("mode", ["pdf", "md", "mixed"])
def test_the_dry_run_price_is_never_below_the_real_runs(env, monkeypatch, mode):
    # The dry run prices without preparing each paper as a session would, so it must stay at or above what the
    # real run then prices, for every input.
    tmp, z, cfg = env
    if mode != "pdf":
        cfg = _with(cfg, extract_input=mode, **{f"extract_{mode}_skill_dir": _skill(tmp, f"paper-extract-{mode}")})
    monkeypatch.setattr(input_items, "choose_pages", lambda data, a, b: PageChoice((3, 4), 4, 0, None))
    code, dry = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True)
    assert code == 0, dry
    code, real = _ingest(cfg, z, _api(FakeClient()), route="batch_api")
    assert code == 0, real
    (dry_expected, dry_most), (real_expected, real_most) = _costs(dry), _costs(real)
    assert dry_expected >= real_expected and dry_most >= real_most, (dry, real)


def test_the_dry_run_copies_and_repairs_no_pdf(env, monkeypatch):
    tmp, z, cfg = env

    def refuse(*args, **kwargs):
        raise AssertionError("the dry run prepared a paper as a session would")
    monkeypatch.setattr(api_route, "_prepare", refuse)
    monkeypatch.setattr(api_route, "prepare", refuse)
    code, text = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True)
    assert code == 0 and "Route: batch_api; 2 requests" in text, text
    assert not (cfg.data_dir / "state.sqlite").exists()


def test_the_dry_run_takes_a_page_count_the_run_log_already_has(env, monkeypatch):
    from zotwise.preflight import sha256
    tmp, z, cfg = env
    code, before = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True, items=["K1"])
    pdf = next(p for p in z.storage.glob("*/paper.pdf") if p.parent.name.endswith("K1"))
    (cfg.data_dir / "run_log.jsonl").write_text(json.dumps(
        {"item_key": "K1", "pages": 40, "sha256_read": sha256(pdf.read_bytes())}) + "\n")
    # Known: the file is not read to count it.
    monkeypatch.setattr(api_route, "pdf_bytes", lambda path: (_ for _ in ()).throw(AssertionError("read")))
    code, after = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True, items=["K1"])
    assert code == 0, after
    assert _costs(after)[0] > _costs(before)[0]


def test_a_pdf_that_cannot_be_counted_is_priced_from_its_file_size(env, monkeypatch):
    tmp, z, cfg = env
    monkeypatch.setattr(api_route, "_count", lambda data: None)
    code, text = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True)
    assert code == 0 and "pages from the file size" in text, text


def test_the_dry_run_leaves_out_a_pdf_too_large_for_one_request_as_the_run_does(env, monkeypatch):
    tmp, z, cfg = env
    # Below any PDF here, so every PDF-only request is over the limit; K1 also has no Markdown in pdf mode.
    monkeypatch.setattr(api_route, "MAX_REQUEST_BYTES", 100)
    code, dry = _ingest(cfg, z, _api(FakeClient()), route="batch_api", dry_run=True)
    assert code == 0 and "not sent (too large for one request): K1 (" in dry and "K2 (" in dry, dry
    assert "Route: batch_api; 0 requests" in dry, dry
    client = FakeClient()
    _ingest(cfg, z, _api(client), route="batch_api")
    assert _sent(client) == {}


def test_a_mime_wrapped_pdf_is_sized_by_the_repaired_bytes_the_run_sends(tmp_path, monkeypatch):
    from zotwise.ingest.queue import Candidate
    from zotwise.ingest.extract import Context
    wrapped = tmp_path / "paper.pdf"
    wrapped.write_bytes(b"x" * 6000)                  # the file on disk, MIME headers and line breaks included
    repaired = b"%PDF-" + b"y" * 2995                 # what a session reads and the request carries, base64
    monkeypatch.setattr(api_route, "pdf_bytes", lambda path: repaired)
    # Over the limit as the wrapped file, under it as the repaired bytes base64-encoded (4000).
    monkeypatch.setattr(api_route, "MAX_REQUEST_BYTES", 4200)
    c = Candidate("KW", "A title", None, str(wrapped), "z" * 64, "ATT", True, None, sha256_read="r" * 64)
    ctx = Context(run_id="r", data_dir=tmp_path, version="0.6.1", model="claude-opus-5-5")
    got = api_route._dry_one(config(tmp_path), c, ctx, {"r" * 64: 5})
    assert isinstance(got, api_route.Request), got
    # Over the limit even repaired: left out.
    monkeypatch.setattr(api_route, "MAX_REQUEST_BYTES", 3900)
    assert isinstance(api_route._dry_one(config(tmp_path), c, ctx, {"r" * 64: 5}), str)
