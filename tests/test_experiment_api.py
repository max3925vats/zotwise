"""The API route: `zotwise experiment api` with a fake Batch client.
No test reaches the network or reads the Keychain."""

import base64
import io
import json
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
from pypdf import PdfWriter

from zotwise.ingest import page_choice as api_pages
from zotwise.experiment.api import ApiOptions, run_api
from zotwise.ingest.page_choice import choose_pages, has_caption, subset_pdf
from zotwise.experiment.api_reply import first_object
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.skill import SKILL_DIR
from zotwise.refs.run import Clients
from zotwise.session_tmp import session_tmp

from ingest_fakes import FIXTURE_060, MODEL, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex
from test_experiment_inputs import _add_markdown


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _pdf(pages: int) -> bytes:
    w = PdfWriter()
    for _ in range(pages):
        w.add_blank_page(100, 100)
    buf = io.BytesIO()
    w.write(buf)
    return buf.getvalue()


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    z.item("K1", pdf=_pdf(3))
    z.item("K2", pdf=_pdf(2))
    cfg = config(tmp_path)
    assert run_ingest(cfg, Options(limit=2), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex())) == 0
    _add_markdown(cfg, "K1", None, tmp_path)
    _add_markdown(cfg, "K2", None, tmp_path)
    lab = tmp_path / "md-paper-extract"
    lab.mkdir()
    text = (SKILL_DIR / "SKILL.md").read_text().replace("name: paper-extract\n", "name: md-paper-extract\n", 1)
    (lab / "SKILL.md").write_text(text.replace('"skill_version": "0.6.1"', '"skill_version": "0.1.0"'))
    return tmp_path, cfg, lab


def _reply(params: Dict[str, Any], behaviour: str = "ok") -> Dict[str, Any]:
    """What the model replies to one request: the fixture with the invocation's key and hash."""
    line = params["messages"][0]["content"][-1]["text"]
    key = re.search(r"item_key=(\S+)", line).group(1)
    record = json.loads(FIXTURE_060.read_text())
    record["source"]["item_key"] = key
    record["source"]["pdf_sha256"] = "0" * 64 if behaviour == "wrong_sha" else re.search(r"pdf_sha256=(\S+)", line).group(1)
    stop = {"refusal": "refusal", "max_tokens": "max_tokens"}.get(behaviour, "end_turn")
    return {"model": MODEL, "stop_reason": stop,
            "stop_details": {"type": "refusal", "category": "cyber"} if behaviour == "refusal" else None,
            "content": [{"type": "thinking", "thinking": ""},
                        {"type": "text", "text": "Here it is:\n" + json.dumps(record)}],
            "usage": {"input_tokens": 1000, "cache_creation_input_tokens": 5000, "cache_read_input_tokens": 0,
                      "output_tokens": 20000}}


class FakeBatches:
    def __init__(self, behaviour: Dict[str, str], status: List[str]):
        self.behaviour, self.status = behaviour, status
        self.created: List[List[Dict[str, Any]]] = []
        self.by_id: Dict[str, List[Dict[str, Any]]] = {}
        self.retrieved = 0

    def create(self, requests):
        self.created.append(requests)
        bid = f"msgbatch_{len(self.created)}"
        self.by_id[bid] = requests
        return {"id": bid}

    def retrieve(self, batch_id):
        self.retrieved += 1
        return {"processing_status": self.status.pop(0) if len(self.status) > 1 else self.status[0]}

    def results(self, batch_id):
        for r in self.by_id[batch_id]:
            how = self.behaviour.get(r["custom_id"], "ok")
            if how == "errored":
                yield {"custom_id": r["custom_id"], "result": {"type": "errored"}}
            else:
                yield {"custom_id": r["custom_id"], "result": {"type": "succeeded", "message": _reply(r["params"], how)}}


class FakeStream:
    def __init__(self, message):
        self.message = message

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get_final_message(self):
        return self.message


class FakeMessages:
    def __init__(self, batches: FakeBatches):
        self.batches = batches
        self.streamed: List[Dict[str, Any]] = []

    def stream(self, **params):
        self.streamed.append(params)
        return FakeStream(_reply(params))


class FakeClient:
    def __init__(self, behaviour: Optional[Dict[str, str]] = None, status: Optional[List[str]] = None):
        self.messages = FakeMessages(FakeBatches(behaviour or {}, status or ["ended"]))


class NoClient:
    def __getattr__(self, name):
        raise AssertionError("a dry run reached the client")


def _api(cfg, client, **kw):
    out = io.StringIO()
    clock = kw.pop("clock", None)
    code = run_api(cfg, ApiOptions(name="alt", **kw), client=client, sleep=lambda s: None, clock=clock, out=out)
    return code, out.getvalue()


def _manifest(cfg) -> List[Dict]:
    return [json.loads(x) for x in (cfg.data_dir / "experiments" / "alt" / "manifest.jsonl").read_text().splitlines()]


def test_dry_run_estimates_and_sends_nothing(env):
    tmp, cfg, lab = env
    code, text = _api(cfg, NoClient(), input="md", items=["K1", "K2"], skill_dir=lab, dry_run=True)
    assert code == 0 and "DRY RUN: nothing sent" in text and "2 requests to send" in text
    assert "a PDF page at 2500 tokens" in text and "api-md_claude-opus-5-5_high_" in text
    assert not (cfg.data_dir / "experiments" / "alt").exists()


def test_pdf_batch_request_shape_and_result(env):
    tmp, cfg, lab = env
    client = FakeClient()
    code, text = _api(cfg, client, input="pdf", items=["K1"])
    assert code == 0, text
    [requests] = client.messages.batches.created
    p = requests[0]["params"]
    assert requests[0]["custom_id"] == "K1" and p["max_tokens"] == 64000 and p["thinking"] == {"type": "adaptive"}
    assert p["output_config"] == {"effort": "high"} and "tools" not in p and "fallbacks" not in p
    assert p["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    assert p["system"][0]["text"].startswith("There are no tools.") and "name: paper-extract" not in p["system"][0]["text"]
    doc, line = p["messages"][0]["content"]
    assert doc["type"] == "document" and base64.standard_b64decode(doc["source"]["data"]).startswith(b"%PDF")
    assert line["text"].startswith('/paper-extract "K1.pdf" model_id=') and "out=" not in line["text"]
    assert "pages=3" in line["text"]
    m = _manifest(cfg)[0]
    assert m["outcome"] == "ok" and m["route"] == "batch" and m["batch_id"] == "msgbatch_1"
    assert m["arm"].startswith("api_claude-opus-5-5_high_") and m["cost_usd"] > 0 and m["turns"] == 1
    root = cfg.data_dir / "experiments" / "alt" / m["arm"]
    assert (root / "K1.1.json").exists() and json.loads((root / "K1.1.log").read_text())["usage"]
    assert not (session_tmp(cfg.data_dir) / "experiments" / "alt").exists()


def test_a_refused_only_run_exits_1(env):
    # A refusal is not a clean run: a script or the app reads the exit code alone.
    tmp, cfg, lab = env
    client = FakeClient({"K1": "refusal"})
    code, _ = _api(cfg, client, input="md", items=["K1"], skill_dir=lab)
    assert code == 1
    assert [m["outcome"] for m in _manifest(cfg)] == ["refused"]


def test_a_max_tokens_reply_is_a_failure_and_exits_1(env):
    tmp, cfg, lab = env
    client = FakeClient({"K1": "max_tokens"})
    code, _ = _api(cfg, client, input="md", items=["K1"], skill_dir=lab)
    assert code == 1
    [m] = _manifest(cfg)
    assert m["outcome"] == "failed" and m["reason"] == "max_tokens reached"


def test_refusal_and_wrong_hash_in_one_run(env):
    tmp, cfg, lab = env
    client = FakeClient({"K1": "refusal", "K2": "wrong_sha"})
    code, _ = _api(cfg, client, input="md", items=["K1", "K2"], skill_dir=lab)
    assert code == 1
    lines = {m["item_key"]: m for m in _manifest(cfg)}
    assert lines["K1"]["outcome"] == "refused" and lines["K1"]["reason"] == "refusal (cyber)"
    assert lines["K2"]["outcome"] == "failed" and "pdf_sha256" in lines["K2"]["reason"]
    content = client.messages.batches.created[0][0]["params"]["messages"][0]["content"]
    assert content[0]["type"] == "text" and content[0]["text"].startswith('---\nzotero_key: "K1"')
    assert content[1]["text"].startswith('/md-paper-extract "K1.md" model_id=')


def test_a_batch_left_open_is_resumed_not_resubmitted(env):
    tmp, cfg, lab = env
    ticks = iter(range(0, 10**9, 25 * 3600))
    client = FakeClient(status=["in_progress"])
    code, text = _api(cfg, client, input="pdf", items=["K1"], clock=lambda: next(ticks))
    assert code == 0 and "has not ended" in text and not (cfg.data_dir / "experiments" / "alt" / "manifest.jsonl").exists()
    client.messages.batches.status = ["ended"]
    code, text = _api(cfg, client, input="pdf", items=["K1"])
    assert code == 0 and "in a submitted batch" in text and "resuming batch msgbatch_1" in text
    # The resume line says how often it polls and how long it waits, as the submit line does.
    assert "resuming batch msgbatch_1 (1 requests); polling every 5 minutes for up to" in text and "hours" in text
    assert len(client.messages.batches.created) == 1 and _manifest(cfg)[0]["outcome"] == "ok"
    code, text = _api(cfg, client, input="pdf", items=["K1"])
    assert code == 0 and "already done" in text and len(client.messages.batches.created) == 1


def test_the_cap_holds_by_the_ceiling(env):
    tmp, cfg, lab = env
    client = FakeClient()
    code, text = _api(cfg, client, input="pdf", items=["K1", "K2"], usd_total=0.01)
    assert "0 of 2 requests fit" in text and client.messages.batches.created == []
    # Requests left over the cap wait for the next run: a normal finish.
    assert code == 0


def test_direct_is_one_paper_streamed(env):
    tmp, cfg, lab = env
    client = FakeClient()
    code, text = _api(cfg, client, input="pdf", items=["K1", "K2"], direct=True)
    assert code == 1 and "one-paper trial" in text and client.messages.streamed == []
    # The dry run refuses the same command the run refuses.
    code, text = _api(cfg, client, input="pdf", items=["K1", "K2"], direct=True, dry_run=True)
    assert code == 1 and "one-paper trial" in text
    code, text = _api(cfg, client, input="pdf", items=["K1"], direct=True)
    assert code == 0 and len(client.messages.streamed) == 1 and _manifest(cfg)[0]["route"] == "direct"


def test_mixed_leaves_out_an_unreadable_text_layer(env):
    tmp, cfg, lab = env
    mixed = tmp / "paper-extract-mixed"
    mixed.mkdir()
    (mixed / "SKILL.md").write_text((lab / "SKILL.md").read_text().replace("md-paper-extract", "paper-extract-mixed"))
    code, text = _api(cfg, NoClient(), input="mixed", items=["K1"], skill_dir=mixed, dry_run=True)
    assert "K1 (unreadable, 0 of 3 pages (0%))" in text      # blank pages: no text layer at all


class _Page:
    def __init__(self, text):
        self.text = text

    def extract_text(self):
        return self.text


class _Reader:
    def __init__(self, texts):
        self.pages = [_Page(t) for t in texts]


PROSE = "word " * 60


def test_caption_rule():
    assert has_caption("Some text\nFig. 3. Breakthrough curves") and has_caption("TABLE IV\nParameters")
    assert has_caption("Figure 12: x") and has_caption("Scheme 1 The route")
    assert not has_caption("as shown in Fig. 3, the curve") and not has_caption("Figures are below")


def test_page_choice_rules(monkeypatch):
    def fake(texts):
        monkeypatch.setattr(api_pages, "PdfReader", lambda _: _Reader(texts))
        return choose_pages(b"", 200, 0.05)
    c = fake([PROSE, PROSE + "\nFig. 1 A", PROSE, PROSE + "\nTable 2 B", PROSE])
    assert c.pages == (2, 4) and c.left_out is None
    c = fake([PROSE + "\nFig. 1", PROSE + "\nFig. 2", PROSE + "\nTable 1", PROSE])
    assert c.left_out == "over_60" and c.share == 0.75
    assert fake(["x", "y", PROSE]).left_out == "unreadable"


def test_subset_keeps_only_the_chosen_pages():
    from pypdf import PdfReader
    assert len(PdfReader(io.BytesIO(subset_pdf(_pdf(5), (2, 4)))).pages) == 2


def test_first_object_skips_prose():
    assert first_object('Sure.\n{"a": {"b": 1}} trailing') == {"a": {"b": 1}}
    assert first_object("no json {here") is None


def test_first_object_passes_a_small_object_before_the_record():
    # A reply may show a small JSON aside (a page list, a note) before the record itself.
    text = 'Pages used: {"pages": [1, 2]}\n\n{"source": {"item_key": "K1"}, "x": {"y": 1}}'
    assert first_object(text) == {"source": {"item_key": "K1"}, "x": {"y": 1}}
    # With no record at all, the first object still comes back, so the check names what was wrong with it.
    assert first_object('{"a": 1} then {"b": 2}') == {"a": 1}


def test_unknown_model_sends_nothing(env):
    tmp, cfg, lab = env
    code, text = _api(cfg, NoClient(), input="pdf", items=["K1"], model="claude-unknown-1")
    assert code == 1 and "no price" in text


def test_the_wait_follows_api_batch_max_wait_hours_and_says_it(env):
    import dataclasses
    tmp, cfg, lab = env
    cfg = dataclasses.replace(cfg, api_batch_max_wait_hours=2.0)
    ticks = iter(range(0, 10**9, 3600))                   # an hour a poll
    client = FakeClient(status=["in_progress"])
    code, text = _api(cfg, client, input="pdf", items=["K1"], clock=lambda: next(ticks))
    assert "for up to 2 hours" in text and "24 hours" not in text
    assert "has not ended" in text
    # The fake clock moves an hour a reading: two reads, at 0 h and 1 h, then the clock reads 2 h and the wait ends.
    assert client.messages.batches.retrieved == 2


def test_a_missing_inventory_is_one_clear_line_and_exit_1(env):
    tmp, cfg, lab = env
    (cfg.zotero_out_dir / "inventory.json").unlink()
    code, text = _api(cfg, NoClient(), input="pdf", items=["K1"], dry_run=True)
    assert code == 1, text
    assert "zotwise zotero inventory" in text and "Traceback" not in text


def test_a_held_library_lock_stops_the_run_before_the_keychain_is_read(env, monkeypatch):
    from zotwise.experiment import api as api_mod
    from zotwise.lock import LIBRARY, locks

    def no_key():
        raise AssertionError("the Keychain was read while another process held the lock")
    monkeypatch.setattr(api_mod, "default_client", no_key)
    monkeypatch.setattr(api_mod, "LOCK_WAIT_SECONDS", 0)
    tmp, cfg, lab = env
    with locks(cfg.data_dir, (LIBRARY,), "a weekly run", lambda m: None):
        code, text = _api(cfg, None, input="pdf", items=["K1"])
    assert code == 5, text


def test_a_key_failure_exits_2(env, monkeypatch):
    from zotwise.discovery.triage.apikey import KeyFailure
    from zotwise.experiment import api as api_mod

    def bad_key():
        raise KeyFailure("the Anthropic API key was rejected")
    monkeypatch.setattr(api_mod, "default_client", bad_key)
    tmp, cfg, lab = env
    code, text = _api(cfg, None, input="pdf", items=["K1"])
    assert code == 2 and "rejected" in text, text


def test_a_reply_for_a_kept_run_does_not_hide_it(env):
    """A second reply for a paper whose run is already kept leaves the kept run counted: no manifest line."""
    tmp, cfg, lab = env
    client = FakeClient()
    code, text = _api(cfg, client, input="pdf", items=["K1"])
    assert code == 0 and [m["outcome"] for m in _manifest(cfg)] == ["ok"], text
    arm = _manifest(cfg)[0]["arm"]
    folder = cfg.data_dir / "experiments" / "alt" / arm
    first = json.loads((folder / "batches.jsonl").read_text().splitlines()[1])
    batches = client.messages.batches
    batches.by_id["msgbatch_9"] = batches.by_id["msgbatch_1"]
    with (folder / "batches.jsonl").open("a") as fh:
        fh.write(json.dumps({"batch_id": "msgbatch_9", "submitted_at": first["submitted_at"],
                             "papers": first["papers"]}) + "\n")
    code, text = _api(cfg, client, input="pdf", items=["K1"])
    assert code == 0, text
    assert [m["outcome"] for m in _manifest(cfg)] == ["ok"] and "already kept" in text


def test_a_pdf_whose_pages_cannot_be_counted_is_left_out_and_named(env):
    """Priced at no pages it could pass the cap and MAX_PAGES unseen, so it is not sent."""
    tmp, cfg, lab = env
    [k2] = [p for p in (tmp / "Zotero" / "storage").rglob("*.pdf") if p.read_bytes() == _pdf(2)]
    k2.write_bytes(b"%PDF-1.4\nnot a real pdf\n%%EOF\n")
    code, text = _api(cfg, NoClient(), input="pdf", items=["K1", "K2"], dry_run=True)
    assert code == 0 and "1 requests to send" in text, text
    assert "K2 (pages could not be counted)" in text


def test_an_sdk_error_is_one_line_and_exit_1(env):
    import anthropic

    class Failing(FakeClient):
        def __init__(self):
            super().__init__()

            def stream(**params):
                raise anthropic.APIError("Connection error.", request=None, body=None)
            self.messages.stream = stream
    tmp, cfg, lab = env
    code, text = _api(cfg, Failing(), input="pdf", items=["K1"], direct=True)
    assert code == 1, text
    assert "Anthropic API" in text and "Connection error" in text and "Traceback" not in text


def test_the_resume_line_reads_the_poll_interval_and_the_wait_from_the_run(env):
    # Not the defaults: --poll-minutes and api_batch_max_wait_hours reach the line as the run uses them.
    import dataclasses
    tmp, cfg, lab = env
    ticks = iter(range(0, 10**9, 25 * 3600))
    client = FakeClient(status=["in_progress"])
    assert _api(cfg, client, input="pdf", items=["K1"], clock=lambda: next(ticks))[0] == 0
    client.messages.batches.status = ["ended"]
    run_cfg = dataclasses.replace(cfg, api_batch_poll_minutes=7, api_batch_max_wait_hours=2.5)
    code, text = _api(run_cfg, client, input="pdf", items=["K1"])
    assert code == 0
    assert "resuming batch msgbatch_1 (1 requests); polling every 7 minutes for up to 2.5 hours" in text, text


def test_open_batches_share_one_wait_not_one_each(env):
    # A batch left open and the one this run submits wait 6 hours in all, as the production rounds do, not 6 hours
    # each one after the other: once the wait is spent, the second batch is looked at once and left for the next run.
    tmp, cfg, lab = env
    ticks = iter(range(0, 10**9, 25 * 3600))
    client = FakeClient(status=["in_progress"])
    assert _api(cfg, client, input="pdf", items=["K1"], clock=lambda: next(ticks))[0] == 0
    batches = client.messages.batches
    batches.retrieved = 0
    hours = iter(range(0, 10**9, 3600))
    code, text = _api(cfg, client, input="pdf", items=["K2"], clock=lambda: next(hours))
    assert code == 0
    assert [len(b) for b in batches.created] == [1, 1]
    assert text.count("has not ended") == 2, text
    # One clock reading an hour apart per poll: about six polls for the first batch, one look at the second.
    assert batches.retrieved <= 8, batches.retrieved
