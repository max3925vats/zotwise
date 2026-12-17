"""Ingest end to end, with the fake Zotero API and the fake extractor.
No test runs claude: every extraction goes through FakeExtractor."""

import contextlib
import hashlib
import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.extract import FAILED, MODEL_MISMATCH, OK, USAGE_LIMIT

from zotwise.refs.run import Clients
from zotwise.session_tmp import session_tmp

from refs_fakes import FakeCrossref, FakeOpenAlex
from ingest_fakes import CURRENT, CLEAN, WRAPPED, FakeExtractor, FakeZotero, config, only_run_logs


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    """Belt and braces: if anything reached the real subprocess call, the test fails."""
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def env(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    return tmp_path, z, config(tmp_path)


def _run(env, extractor=None, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    with contextlib.redirect_stderr(io.StringIO()) as err:
        code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                          refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue() + err.getvalue()   # as a terminal shows them, 2>&1


def _db(cfg) -> sqlite3.Connection:
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    return conn


def _log(cfg):
    return [json.loads(line) for line in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def _out(cfg, key):
    return cfg.data_dir / "out" / CURRENT / f"{key}.json"


def test_ok_run_extracts_renders_and_logs(env):
    tmp, z, cfg = env
    for key, added in (("KOLD", "2020-01-01"), ("KNEW", "2025-01-01"), ("KMID", "2022-01-01")):
        z.item(key, added=added)
    fake = FakeExtractor()
    code, text = _run(env, fake, limit=2)
    assert code == 0
    assert [a[2].split("item_key=")[1] for a in fake.calls] == ["KNEW", "KMID"]   # newest first, limit 2
    assert _out(cfg, "KNEW").exists() and not _out(cfg, "KOLD").exists()
    assert (cfg.data_dir / "logs" / CURRENT / "KNEW.log").exists()
    assert not list(session_tmp(cfg.data_dir).iterdir())
    notes = sorted(p.name for p in (cfg.vault_root / "Literature" / "Extractions").glob("*.md"))
    assert notes == ["Kmid - 2001.md", "Knew - 2001.md"]
    lines = _log(cfg)
    assert [ln["type"] for ln in lines] == ["paper", "paper", "run"]
    assert lines[-1]["outcomes"] == {OK: 2} and lines[-1]["render"]["notes_changed"] == 2
    assert (cfg.data_dir / "zotero" / "inventory.json").exists() and not (cfg.data_dir / "library.lock").exists()
    assert "Summary: 2 ok, 0 failed, 0 refused, 0 model mismatches" in text and "stopped" not in text
    # One line per finished paper, no queue listing, the log path last.
    assert "\nok             KNEW  Title of KNEW" in text and "  1. KNEW" not in text
    assert text.rstrip().splitlines()[-1].startswith(f"Log: {cfg.data_dir / 'logs' / 'runs'}")


def test_temp_copy_repaired_with_both_hashes_and_zotero_untouched(env):
    tmp, z, cfg = env
    z.item("KWRAP", pdf=WRAPPED)
    zotero_file = next((tmp / "Zotero" / "storage").rglob("paper.pdf"))
    fake = FakeExtractor()
    assert _run(env, fake)[0] == 0
    assert zotero_file.read_bytes() == WRAPPED
    row = _db(cfg).execute("SELECT * FROM extractions").fetchone()
    assert row["sha256_zotero"] == hashlib.sha256(WRAPPED).hexdigest()
    # The repair keeps %PDF- through the last %%EOF, as the lab preflight does.
    assert row["sha256_read"] == hashlib.sha256(CLEAN.rstrip(b"\n")).hexdigest()
    assert f"pdf_sha256={row['sha256_read']}" in fake.calls[0][2]
    # The record carries the hash it was given, and the note shows it.
    note = next((cfg.vault_root / "Literature" / "Extractions").glob("*.md")).read_text()
    assert f"\npdf_sha256: {row['sha256_read']}\n" in note
    assert _log(cfg)[0]["repaired"] is True
    assert not list(session_tmp(cfg.data_dir).iterdir())


def test_model_mismatch_kept_flagged_and_not_rerun(env):
    tmp, z, cfg = env
    z.item("KMIS")
    code, text = _run(env, FakeExtractor({"KMIS": "mismatch"}))
    assert code == 0 and _out(cfg, "KMIS").exists()
    row = _db(cfg).execute("SELECT outcome, model_mismatch, models_served FROM extractions").fetchone()
    assert row["outcome"] == MODEL_MISMATCH and row["model_mismatch"] == 1
    assert json.loads(row["models_served"]) == ["claude-sonnet-5-5"]
    assert "KMIS (claude-sonnet-5-5)" in text
    fake = FakeExtractor()
    _run(env, fake)
    assert fake.calls == []                                   # never re-run automatically


@pytest.mark.parametrize("mode,moved", [("no_json", False), ("bad_json", True), ("wrong_key", True),
                                        ("list_json", True), ("failed_reply", False)])
def test_failure_outcomes(env, mode, moved):
    tmp, z, cfg = env
    z.item("KBAD")
    code, text = _run(env, FakeExtractor({"KBAD": mode}))
    assert code == 0        # the run finished; the failure is counted and reported, not an exit code
    assert _db(cfg).execute("SELECT outcome FROM extractions").fetchone()["outcome"] == FAILED
    assert not _out(cfg, "KBAD").exists()
    assert bool(list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("KBAD.*.json"))
                if (cfg.data_dir / "out" / CURRENT / "_invalid").exists() else False) == moved
    if mode == "failed_reply":
        assert "FAILED: Read tool could not open the file" in text


def test_retry_then_hold_then_clear_hold(env, verbose):
    tmp, z, cfg = env
    z.item("KFAIL")
    fail = FakeExtractor({"KFAIL": "no_json"})
    _run(env, fail)
    assert _db(cfg).execute("SELECT count, held FROM failures").fetchone()[:] == (1, 0)
    _run(env, fail)                                           # retried on the next run, fails again
    assert _db(cfg).execute("SELECT count, held FROM failures").fetchone()[:] == (2, 1)
    assert len(fail.calls) == 2
    code, text = _run(env, fail)
    assert len(fail.calls) == 2 and "Held after failures: 1 (KFAIL)" in text      # held: not queued, listed every run
    status = io.StringIO()
    command._status(cfg, status)
    assert "Held after failures: 1\n  KFAIL (2 failures" in status.getvalue()
    out = io.StringIO()
    assert command._clear_hold(cfg, ["KFAIL", "KOTHER"], out) == 0 and "Released: KFAIL" in out.getvalue()
    _run(env, fail)
    assert len(fail.calls) == 3
    # Release clears the flag only: one more try, and its failure holds the paper again.
    assert _db(cfg).execute("SELECT count, held FROM failures").fetchone()[:] == (3, 1)


def test_usage_limit_stops_without_counting_a_failure(env):
    tmp, z, cfg = env
    for key, added in (("K1", "2025-03-01"), ("K2", "2025-02-01"), ("K3", "2025-01-01")):
        z.item(key, added=added)
    for mode in ("limit", "limit_synthetic", "limit_stderr"):
        fake = FakeExtractor({"K2": mode})
        code, text = _run(env, fake, limit=5)
        assert "usage or rate limit at K2" in text
        assert _db(cfg).execute("SELECT COUNT(*) FROM failures").fetchone()[0] == 0
        assert _log(cfg)[-2]["outcome"] == USAGE_LIMIT and _log(cfg)[-1]["stopped"].startswith("usage")
    assert not _out(cfg, "K2").exists() and not _out(cfg, "K3").exists()     # stopped, K3 never ran
    code, text = _run(env, None, dry_run=True)
    assert "  1. K2 " in text                             # still queued


def test_three_consecutive_failures_stop(env):
    tmp, z, cfg = env
    for i in range(5):
        z.item(f"K{i}", added=f"2025-0{9 - i}-01")
    fake = FakeExtractor({f"K{i}": "no_json" for i in range(5)})
    code, text = _run(env, fake, limit=5)
    assert len(fake.calls) == 3 and "3 consecutive failures" in text


def test_ok_between_failures_resets_the_count(env):
    tmp, z, cfg = env
    for i in range(5):
        z.item(f"K{i}", added=f"2025-0{9 - i}-01")
    fake = FakeExtractor({"K0": "no_json", "K1": "no_json", "K3": "no_json", "K4": "no_json"})
    _run(env, fake, limit=5)
    assert len(fake.calls) == 5


def test_rerun_supersedes_then_reextracts(env):
    tmp, z, cfg = env
    z.item("KRE")
    _run(env)
    old = json.loads(_out(cfg, "KRE").read_text())
    fake = FakeExtractor()
    code, text = _run(env, fake, limit=1, rerun=["KRE"])
    assert code == 0 and len(fake.calls) == 1
    superseded = cfg.data_dir / "out" / CURRENT / "_superseded" / f"KRE.{old['source']['pdf_sha256'][:8]}.json"
    assert json.loads(superseded.read_text()) == old and _out(cfg, "KRE").exists()


def test_rerun_of_a_held_paper_keeps_its_json(env):
    tmp, z, cfg = env
    z.item("KRE")
    _run(env)
    conn = _db(cfg)
    conn.execute("INSERT INTO failures VALUES ('KRE', ?, 2, 'x', 1)", (CURRENT,))
    conn.commit()
    fake = FakeExtractor()
    _run(env, fake, limit=1, rerun=["KRE"])
    assert fake.calls == [] and _out(cfg, "KRE").exists()


def test_invalid_json_moved_and_requeued(env):
    tmp, z, cfg = env
    z.item("KINV")
    _out(cfg, "KINV").parent.mkdir(parents=True)
    _out(cfg, "KINV").write_text("{truncated")
    fake = FakeExtractor()
    _run(env, fake)
    assert len(fake.calls) == 1 and json.loads(_out(cfg, "KINV").read_text())["source"]["item_key"] == "KINV"
    assert list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("KINV.*.json"))


def test_lock_refuses_a_second_run(env):
    tmp, z, cfg = env
    z.item("K1")
    cfg.data_dir.mkdir()
    (cfg.data_dir / "library.lock").write_text("pid 1 run X\n")
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert code == 5 and "another zotwise run" in text and fake.calls == []
    assert not (cfg.data_dir / "state.sqlite").exists()


def test_zotero_unreachable_exits_2_writing_nothing(env):
    tmp, z, cfg = env
    z.item("K1")
    z.down = True
    code, text = _run(env)
    # One line on each stream: stdout's log path, then the error on stderr.
    lines = text.splitlines()
    assert code == 2 and len(lines) == 2 and lines[0].startswith("Log: ") and "unreachable" in lines[1]
    assert only_run_logs(cfg.data_dir)                                   # lock released, nothing but the log


def test_zotero_going_away_during_the_inventory_read_exits_2_writing_nothing(env):
    tmp, z, cfg = env
    z.item("K1")
    from zotwise.zotero.api import ZoteroUnreachable
    calls = []

    def goes_away(url):
        calls.append(url)
        if len(calls) > 1:                       # the one-record probe answers; the inventory read does not
            raise ZoteroUnreachable(f"no answer from {url}")
        return z(url)

    code, text = _run((tmp, goes_away, cfg))
    assert code == 2 and len(calls) > 1 and "unreachable, nothing written" in text
    assert not (cfg.zotero_out_dir / "inventory.json").exists()
    assert only_run_logs(cfg.data_dir)


def test_an_unstable_inventory_read_exits_1_writing_nothing(env):
    tmp, z, cfg = env
    z.item("K1")
    from zotwise.zotero.api import InventoryUnstable

    def unstable(url):
        if "limit=1&" in url or url.endswith("limit=1"):
            return z(url)
        raise InventoryUnstable("the library changed during the read")

    code, text = _run((tmp, unstable, cfg))
    assert code == 1 and "library read refused, nothing written" in text
    assert not (cfg.zotero_out_dir / "inventory.json").exists()
    assert only_run_logs(cfg.data_dir)


def test_dry_run_changes_nothing(env):
    tmp, z, cfg = env
    z.item("K1")
    z.item("KBOOK", item_type="book")
    z.item("KNOPDF", pdf=None)
    z.item("KS1", pdf=b"%PDF-1.4\nsame\n%%EOF\n")
    z.item("KS2", pdf=b"%PDF-1.4\nsame\n%%EOF\n")
    fake = FakeExtractor()
    code, text = _run(env, fake, dry_run=True)
    assert code == 0 and fake.calls == [] and only_run_logs(cfg.data_dir)
    # One line of the non-zero counts by default.
    assert "Held back, by the first rule that fails: type 1, no_pdf 1, shared_pdf 2" in text
    assert "Shared-PDF holds: KS1, KS2" in text
    assert "References (runs on every real run, extracting or not; no network now)" in text


def test_step_6b_resolves_this_runs_key_citations_then_renders(env, monkeypatch, verbose):
    tmp, z, cfg = env
    z.item("K1")
    crossref, openalex = FakeCrossref(), FakeOpenAlex()

    def run():
        out = io.StringIO()
        # --verbose: the signal's per-paper lines are hidden by default.
        code = run_ingest(cfg, Options(verbose=True), fetch=z, extractor=FakeExtractor(), out=out,
                          refs_clients=Clients(crossref, openalex))
        return code, out.getvalue()

    code, text = run()
    # No hit for any of the fixture's 19 key citations: all unmatched, so the paper crosses the 40% signal.
    assert code == 0 and len(crossref.calls) == 19
    assert "References: OpenAlex: 0 of 0 due items fetched; Crossref: 19 of" in text
    assert "Key citations 40% or more unmatched (5 or more citations): 1\n  K1 (19 of 19)" in text
    line = _log(cfg)[-1]
    assert line["references"][1].startswith("Crossref: 19 of") and line["references_signal"][0]["item_key"] == "K1"
    note = next((tmp / "vault" / "Literature" / "Extractions").glob("*.md")).read_text()
    assert "## Cited by (in this library)\n\nNot cited by any paper in the library." in note
    status = io.StringIO()
    command._status(cfg, status)
    assert "Key citations 40% or more unmatched (5 or more citations): 1\n  K1 (19 of 19)" in status.getvalue()
    run()
    assert len(crossref.calls) == 19                  # unmatched strings wait 90 days


def test_items_restricts_run_and_reports_skipped(env):
    tmp, z, cfg = env
    z.item("KA", added="2025-01-01")
    z.item("KB", added="2020-01-01")
    z.item("KBOOK", item_type="book")
    fake = FakeExtractor()
    code, text = _run(env, fake, items=["KB", "KBOOK", "KGONE", "KA"], limit=1)
    assert [a[2].split("item_key=")[1] for a in fake.calls] == ["KB"]
    assert "KBOOK (type)" in text and "KGONE (not in Zotero)" in text


def test_run_log_is_append_only(env):
    tmp, z, cfg = env
    z.item("K1")
    _run(env)
    first = (cfg.data_dir / "run_log.jsonl").read_text()
    _run(env)
    assert (cfg.data_dir / "run_log.jsonl").read_text().startswith(first)
    assert [ln["type"] for ln in _log(cfg)] == ["paper", "run", "run"]


def test_item_gone_from_zotero_flagged(env):
    tmp, z, cfg = env
    z.item("K1")
    z.item("K2")
    _run(env, limit=2)
    z.top = [t for t in z.top if t["key"] != "K2"]
    code, text = _run(env)
    assert "Items gone from Zotero: 1" in text
    assert _db(cfg).execute("SELECT in_zotero FROM items WHERE item_key = 'K2'").fetchone()[0] == 0


def test_render_retried_until_it_succeeds(env, monkeypatch):
    tmp, z, cfg = env
    z.item("K1")
    from zotwise.ingest import render_step
    real = render_step.render_corpus
    monkeypatch.setattr("zotwise.ingest.driver.render_corpus", lambda c, s, r=None, f="": {"failed": ["boom"]})
    code, text = _run(env)
    # Listed in the summary, never an exit code.
    assert code == 0 and "Render: FAILED" in text and "Render failures: boom" in text
    monkeypatch.setattr("zotwise.ingest.driver.render_corpus", real)
    code, text = _run(env)                                  # nothing new extracted, render still owed
    assert "notes changed 1" in text
    code, text = _run(env)
    assert "Render: not needed" in text


def test_one_note_failing_to_render_exits_0(env, monkeypatch):
    tmp, z, cfg = env
    z.item("K1")
    z.item("K2")
    from zotwise.ingest import render_step
    real = render_step.render_corpus

    def one_note_fails(c, s, r=None, f=""):
        result = real(c, s, r, f)
        return {**result, "failed": ["K2: unassigned field(s): key_citations.evidence_location"]}
    monkeypatch.setattr("zotwise.ingest.driver.render_corpus", one_note_fails)
    code, text = _run(env)
    assert code == 0 and "Render failures: K2: unassigned field(s)" in text and "1 failed" in text
    assert _log(cfg)[-1]["outcomes"]["ok"] == 2


def test_zotero_field_change_alone_triggers_render(env):
    tmp, z, cfg = env
    z.item("K1")
    _run(env)
    assert "Render: not needed" in _run(env)[1]
    z.top[0]["data"]["title"] = "A corrected title"
    code, text = _run(env)
    assert "notes changed 1" in text


@pytest.mark.parametrize("where", ["inventory read", "queue"])
@pytest.mark.parametrize("stop", ["SIGTERM", "Ctrl-C"])
def test_a_stop_before_the_extractions_still_writes_the_interrupted_run_line(env, monkeypatch, where, stop):
    # The longest step before any session is the full inventory read; a stop there (or while the queue is being
    # worked out) is still a run that was interrupted, and the run log says so.
    import signal
    from zotwise.ingest import driver
    from zotwise.lock import Interrupted
    tmp, z, cfg = env
    z.item("K1")

    def stop_here(*args, **kwargs):
        if stop == "SIGTERM":
            raise Interrupted(signal.SIGTERM)
        raise KeyboardInterrupt

    if where == "inventory read":
        monkeypatch.setattr(driver, "build_inventory", stop_here)
    else:
        monkeypatch.setattr(driver, "extracted_keys", stop_here)
    code, text = _run(env)
    assert code == (143 if stop == "SIGTERM" else 130), text
    runs = [line for line in _log(cfg) if line.get("type") == "run"]
    assert len(runs) == 1 and runs[0]["outcome"] == "interrupted", runs
    assert runs[0]["interrupted"] == ("SIGTERM" if stop == "SIGTERM" else "Ctrl-C")
    assert not (cfg.data_dir / "library.lock").exists()
