"""`zotwise check` end to end on a library built by a fake ingest run. No test runs
claude: the JSONs come from FakeExtractor and are then given rows that match, or do not match, their PDFs."""

import io
import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from zotwise.checks import run as run_mod
from zotwise.checks import store
from zotwise.checks.rows import Thresholds
from zotwise.checks.run import EXIT_UNSET, run_check, suspects
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
from zotwise.refs.run import Clients

from checks_fakes import text_pdf
from ingest_fakes import CURRENT, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

GOOD = ("GOODPAP1", "Binding capacity of protein A resins",
        "The dynamic binding capacity was 41.5 mg/mL at a residence time of 4 min.")
BAD = ("BADPAPR2", "Viral clearance by anion exchange membranes",
       "Log reduction values above 5.2 were seen for MVM at pH 7.0 in all runs.")


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


@pytest.fixture()
def lib(tmp_path: Path):
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    cfg = replace(config(tmp_path), check_quote_threshold=85.0, check_title_threshold=80.0,
                  check_unreadable_min_chars=20, check_unreadable_max_bad_share=0.3, check_suspect_rows=1,
                  check_suspect_share=0.33)
    for key, title, body in (GOOD, BAD):
        z.item(key, title=title, pdf=text_pdf([f"Journal\n{title}\nAuthors", "Introduction " * 8, body]))
    run_ingest(cfg, Options(), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    # The quotes: GOOD's is on its page; BAD's first has a changed number, its second is not on the page at all.
    # Parameters: one in the text, one not.
    for key, quotes in ((GOOD[0], ["binding capacity was 41.5 mg/mL at a residence time of 4 min"]),
                        (BAD[0], ["Log reduction values above 2.5 were seen for MVM at pH 7.0",
                                  "Hollow fibre membranes fouled quickly when the feed held aggregates"])):
        path = cfg.data_dir / "out" / CURRENT / f"{key}.json"
        record = json.loads(path.read_text())
        record["quantitative_results"] = [{"claim": f"claim of {key}", "value": "v", "units": "u", "conditions": "c",
                                           "evidence_location": "Results, PDF p. 3", "evidence_quote": q}
                                          for q in quotes]
        record["bib"]["doi"] = f"10.9999/{key.lower()}"
        record["key_parameters"] = [{"name": "pH", "value": "7.0", "units": "", "note": ""}] if key == BAD[0] else []
        path.write_text(json.dumps(record))
    return tmp_path, z, cfg


def _check(cfg, *args, **kw):
    out = io.StringIO()
    code = run_check(cfg, kw.get("items"), kw.get("dry_run", False), kw.get("keys_only", False), out)
    return code, out.getvalue()


def _rows(cfg):
    conn = sqlite3.connect(cfg.checks_path)
    return {(r[0], r[1], r[2]): r[3] for r in conn.execute("SELECT item_key, field, position, outcome FROM row_checks")}


def test_it_refuses_with_one_line_while_a_threshold_is_unset(lib):
    tmp, z, cfg = lib
    code, text = _check(replace(cfg, check_suspect_rows=None))
    assert code == EXIT_UNSET and text.count("\n") == 1 and "not set yet" in text
    assert not cfg.checks_path.exists()


def test_a_check_flags_rows_lists_suspects_and_logs_a_line(lib):
    tmp, z, cfg = lib
    code, text = _check(cfg)
    assert code == 0
    assert _rows(cfg) == {("GOODPAP1", "results", 1): "found", ("BADPAPR2", "results", 1): "number_mismatch",
                          ("BADPAPR2", "results", 2): "not_found", ("BADPAPR2", "parameters", 1): "found"}
    assert "Check: 2 papers checked, 0 up to date, 0 not checked" in text
    assert "Suspects: 1\n  BADPAPR2  Badpapr2 2001  1 of 2 quotes not_found" in text
    # The suspect's not_found rows are listed, not its number mismatches.
    assert "results 2 not_found: claim of BADPAPR2 (Results, PDF p. 3)" in text
    assert "number_mismatch: claim of" not in text
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["type"] == "check" and line["new_suspects"] == ["BADPAPR2"] and line["flagged_rows"] == 2
    assert "\u2014" not in text


def test_a_paper_is_checked_again_only_when_it_changed(lib):
    tmp, z, cfg = lib
    _check(cfg)
    code, text = _check(cfg)
    assert "Check: 0 papers checked, 2 up to date" in text
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["new_suspects"] == [] and line["suspects"] == ["BADPAPR2"]
    # New thresholds: everything is due again.
    code, text = _check(replace(cfg, check_quote_threshold=80.0))
    assert "Check: 2 papers checked" in text
    # A suspect that was already one before the thresholds changed is not new.
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["new_suspects"] == [] and line["suspects"] == ["BADPAPR2"]
    # The suspect rule acts on stored outcomes: changing it checks nothing again.
    code, text = _check(replace(cfg, check_quote_threshold=80.0, check_suspect_share=0.9))
    assert "Check: 0 papers checked, 2 up to date" in text and "Suspects: 0" in text


def test_items_restricts_and_names_what_is_not_extracted(lib):
    tmp, z, cfg = lib
    code, text = _check(cfg, items=["GOODPAP1", "NOTHERE9"])
    assert "Check: 1 papers checked" in text and "not checked NOTHERE9: not extracted" in text


def test_suspects_prints_the_keys_only(lib):
    tmp, z, cfg = lib
    code, text = _check(cfg, keys_only=True)
    assert code == 0 and text == "BADPAPR2\n"


def test_a_dry_run_writes_nothing_but_its_log(lib):
    tmp, z, cfg = lib
    code, text = _check(cfg, dry_run=True)
    assert code == 0 and "Would check 2 papers" in text and not cfg.checks_path.exists()
    assert "Hubs ask cannot read: " in text


def test_a_dry_run_reads_and_reports_before_calibration(lib):
    tmp, z, cfg = lib
    code, text = _check(replace(cfg, check_quote_threshold=None), dry_run=True)
    # It lists what is due and says a real check would refuse; it writes nothing.
    assert code == 0 and "Would check 2 papers" in text and "not set yet" in text
    assert not cfg.checks_path.exists()


def test_a_paper_that_left_the_library_is_left_out_of_suspects_and_counts_but_kept(lib, monkeypatch):
    tmp, z, cfg = lib
    _check(cfg)
    real = run_mod.load_library

    def without_bad(c):
        lib_ = real(c)
        # As eligibility shows a paper taken out of the library: still extracted, no longer in the corpus.
        return replace(lib_, why_out={**lib_.why_out, BAD[0]: "removed"})
    monkeypatch.setattr(run_mod, "load_library", without_bad)
    code, text = _check(cfg)
    assert "Suspects: 0" in text and "BADPAPR2" not in text.split("Rows, all checked papers:")[1]
    assert "Rows, all checked papers: found 1, number_mismatch 0, not_found 0" in text
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["suspects"] == []
    assert _check(cfg, dry_run=True, keys_only=True) == (0, "")
    # The stored rows stay, so the paper coming back needs no new check.
    assert ("BADPAPR2", "results", 2) in _rows(cfg)
    monkeypatch.setattr(run_mod, "load_library", real)
    code, text = _check(cfg)
    assert "Check: 0 papers checked, 2 up to date" in text and "Suspects: 1" in text
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["suspects"] == ["BADPAPR2"]


@pytest.mark.parametrize("workers", [1, 4])
def test_rows_citing_pages_past_the_pdf_are_counted_in_the_log_line(lib, workers):
    tmp, z, cfg = lib
    path = cfg.data_dir / "out" / CURRENT / f"{GOOD[0]}.json"
    record = json.loads(path.read_text())
    record["quantitative_results"][0]["evidence_location"] = "Results, PDF p. 40"
    path.write_text(json.dumps(record))
    code, text = _check(replace(cfg, check_workers=workers))
    assert _rows(cfg)[("GOODPAP1", "results", 1)] == "page_out_of_range"
    assert "page_out_of_range 1" in text
    line = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()][-1]
    assert line["page_out_of_range_rows"] == 1 and line["page_out_of_range_keys"] == ["GOODPAP1"]


def test_a_changed_pdf_is_not_checked(lib):
    tmp, z, cfg = lib
    (z.storage / "A0GOODPA" / "paper.pdf").write_bytes(text_pdf(["Another file"]))
    run_ingest(cfg, Options(dry_run=False, limit=0), fetch=z, extractor=FakeExtractor(), out=io.StringIO(),
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    code, text = _check(cfg)
    assert "not checked GOODPAP1: PDF changed since extraction" in text
    assert all(k[0] != "GOODPAP1" for k in _rows(cfg))


def test_a_held_lock_stops_it(lib):
    tmp, z, cfg = lib
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {__import__('os').getpid()} ingest\n")
    code, text = _check(cfg)
    assert code == 5 and not cfg.checks_path.exists()
    assert run_mod.REFUSED not in text


T = Thresholds(quote=80.0, title=85.0, min_chars=200, max_bad_share=0.05, suspect_rows=5, suspect_share=0.33)


def _suspects(tmp_path: Path, papers, released=None):
    """papers: key -> (attachment outcome, sha256_read, [(field, position, outcome, score)])."""
    conn = store.connect(tmp_path / "s.sqlite")
    for key, (attachment, sha, rows) in papers.items():
        store.write_paper(conn, key, [(f, p, o, sc, "3") for f, p, o, sc in rows], attachment, 90.0, "t", sha, "x")
    conn.commit()
    try:
        return suspects(conn, T, released)
    finally:
        conn.close()


def _quotes(missing: int, found: int, extra=()):
    rows = [("results", i + 1, "not_found", 40.0) for i in range(missing)]
    rows += [("results", missing + i + 1, "found", 99.0) for i in range(found)]
    return rows + list(extra)


def test_the_share_rule_needs_both_the_count_and_the_share(tmp_path):
    got = _suspects(tmp_path, {
        "AAAA0001": ("title_found", "a", _quotes(5, 10)),     # 5 of 15: at the share (0.33 of 15 is 4.95)
        "AAAA0002": ("title_found", "b", _quotes(5, 11)),     # 5 of 16: below the share
        "AAAA0003": ("title_found", "c", _quotes(4, 0)),      # all missing, but only 4
        # Number checks (no score) and unreadable quotes are not scored quotes: 5 of 10 here.
        "AAAA0004": ("title_found", "d", _quotes(5, 5, [("results", 20, "not_verifiable", None),
                                                        ("results", 21, "not_found", None),
                                                        ("parameters", 1, "not_found", None)])),
    })
    assert got == {"AAAA0001": ["5 of 15 quotes not_found"], "AAAA0004": ["5 of 10 quotes not_found"]}


def test_number_mismatches_alone_make_no_suspect(tmp_path):
    rows = [("results", i + 1, "number_mismatch", 97.0) for i in range(12)]
    assert _suspects(tmp_path, {"AAAA0001": ("title_found", "a", rows)}) == {}


def test_a_released_paper_is_not_a_wrong_pdf_suspect(tmp_path):
    papers = {"AAAA0001": ("title_not_found", "accepted", _quotes(0, 3))}
    assert _suspects(tmp_path, papers) == {"AAAA0001": ["wrong_pdf"]}
    assert _suspects(tmp_path, papers, {"AAAA0001": "accepted"}) == {}


def test_a_released_paper_whose_file_changes_is_checked_again(tmp_path):
    # Its new file is due, and the release does not cover it: wrong_pdf again if its title is missing.
    assert store.is_due({"AAAA0001": ("accepted", "x")}, "AAAA0001", "another", "x")
    papers = {"AAAA0001": ("title_not_found", "another", _quotes(0, 3))}
    assert _suspects(tmp_path, papers, {"AAAA0001": "accepted"}) == {"AAAA0001": ["wrong_pdf"]}


def test_one_worker_and_four_write_the_same_rows(lib):
    # Workers read and score, the parent writes in queue order; the rows do not depend on it.
    tmp, z, cfg = lib
    full = lambda conn: sorted(conn.execute("SELECT item_key, field, position, outcome, score FROM row_checks"))  # noqa: E731
    got = {}
    for n in (1, 4):
        if cfg.checks_path.exists():
            cfg.checks_path.unlink()
        code, text = _check(replace(cfg, check_workers=n))
        assert code == 0 and "Check: 2 papers checked" in text
        conn = sqlite3.connect(cfg.checks_path)
        got[n] = full(conn)
        conn.close()
    assert got[1] == got[4] and len(got[1]) == 4


def test_the_pool_reports_a_failing_task_alone_and_in_order():
    from zotwise.checks import pool
    results = {}

    def done(i, result):
        results[i] = result
    pool.ordered([("GOOD",), ("BOOM",), ("GOOD",)], _maybe_fail, 2, done)
    assert [results[i][0] for i in range(3)] == [pool.OK, pool.CRASHED, pool.OK]
    assert "ValueError: bad PDF" in results[1][1]


def _maybe_fail(key):
    if key == "BOOM":
        raise ValueError("bad PDF")
    return "ok", key


def test_items_after_a_threshold_change_refuses_before_deleting_anything(lib, capsys):
    tmp, z, cfg = lib
    _check(cfg)
    before = _rows(cfg)
    changed = replace(cfg, check_quote_threshold=80.0)
    # Through stdout, so the refusal is seen to go to stderr as an error line.
    code = run_check(changed, ["GOODPAP1"], False, False, sys.stdout)
    captured = capsys.readouterr()
    refusal = ("check --items refused: the thresholds or match rules changed since the stored results; "
               "run a full `zotwise check` first")
    assert code == 1
    assert refusal in captured.err and refusal not in captured.out
    assert _rows(cfg) == before
    conn = sqlite3.connect(cfg.checks_path)
    assert conn.execute("SELECT COUNT(*) FROM paper_checks").fetchone()[0] == 2
    conn.close()
    # Its dry run says the same, and so does a plain dry run, which counts every paper due.
    code, text = _check(changed, items=["GOODPAP1"], dry_run=True)
    assert code == 0 and refusal in text
    code, text = _check(changed, dry_run=True)
    assert code == 0 and "Would check 2 papers (0 up to date" in text
    assert "thresholds or match rules changed since the stored results" in text
    # A full check resets and rechecks everything, after which --items runs again.
    code, text = _check(changed)
    assert code == 0 and "Check: 2 papers checked" in text
    code, text = _check(changed, items=["GOODPAP1"])
    assert code == 0 and "Check: 0 papers checked, 1 up to date" in text


def test_items_on_an_empty_store_is_not_refused(lib):
    tmp, z, cfg = lib
    code, text = _check(cfg, items=["GOODPAP1"])
    assert code == 0 and "Check: 1 papers checked" in text


def test_stored_suspects_under_other_thresholds_say_so_on_stderr(lib, capsys):
    tmp, z, cfg = lib
    _check(cfg)
    capsys.readouterr()
    # The keys still print alone on stdout, for scripts; the warning goes to stderr.
    code = run_check(replace(cfg, check_quote_threshold=80.0), None, True, True, sys.stdout)
    captured = capsys.readouterr()
    assert code == 0 and captured.out == "BADPAPR2\n"
    assert "stored under other thresholds" in captured.err
    # Under the same thresholds nothing is said.
    run_check(cfg, None, True, True, sys.stdout)
    assert "stored under other thresholds" not in capsys.readouterr().err


def test_with_workers_a_paper_whose_pdf_cannot_be_read_is_not_checked_alone(lib):
    tmp, z, cfg = lib
    pdf = next(p for p in z.storage.glob("*/*.pdf") if "Viral clearance" in p.read_bytes().decode("latin-1"))
    pdf.unlink()
    code, text = _check(replace(cfg, check_workers=4))
    assert code == 0 and "Check: 1 papers checked" in text, text
    assert "not checked BADPAPR2: " in text and "not checked GOODPAP1" not in text
    assert {k for k, *_ in _rows(cfg)} == {"GOODPAP1"}


def test_a_worker_that_failed_is_written_as_check_failed(lib):
    from zotwise.checks import pool
    from zotwise.checks.run import Report, _write_one
    from zotwise.eligibility import load_library
    tmp, z, cfg = lib
    report = Report(run_id="R", started="now")
    conn = store.connect(cfg.checks_path)
    try:
        _write_one(conn, load_library(cfg), "BADPAPR2", (pool.CRASHED, "ValueError: bad PDF"), report)
    finally:
        conn.close()
    assert report.not_checked == {"BADPAPR2": "check failed: ValueError: bad PDF"}
