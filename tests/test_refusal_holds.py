"""Holds on extracted papers, `--refused` and refusal holds
on the run's model, and `ingest rerun --extracted-with MODEL`.

A dry run once listed five papers extracted with claude-opus-5 as held, because their earlier
claude-opus-5-5 refusal holds were checked before their JSONs. No test runs claude: FakeExtractor stands in.
"""

import io
import json
import sqlite3
from pathlib import Path

import pytest

from zotwise.ingest import command
from zotwise.ingest import state as st
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from refs_fakes import FakeCrossref, FakeOpenAlex
from ingest_fakes import CURRENT, MODEL, FakeExtractor, FakeZotero, config

OPUS5 = "claude-opus-5"
REFUSE = "refusal:TEST0019"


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


def _status(cfg) -> str:
    out = io.StringIO()
    command._status(cfg, out)
    return out.getvalue()


def _json(cfg, key: str) -> dict:
    return json.loads((cfg.data_dir / "out" / CURRENT / f"{key}.json").read_text())


def _refused_then_extracted(env, *keys: str) -> None:
    """Each key refused three times by the configured model (held), then extracted with claude-opus-5."""
    for _ in range(3):
        _run(env, FakeExtractor({k: REFUSE for k in keys}), items=list(keys))
    _run(env, FakeExtractor(), refused=True, model=OPUS5)


def _line(text: str, title: str) -> str:
    return next(x for x in text.splitlines() if x.startswith(title))


# --- extracted beats holds -----------------------------------------------------------------------------------

def test_an_extracted_paper_with_a_refusal_hold_counts_as_extracted(env, verbose):
    tmp, z, cfg = env
    z.item("KA")
    _refused_then_extracted(env, "KA")
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    # The hold row is never deleted or reset.
    assert conn.execute("SELECT model, count, held FROM refusals").fetchall() == [(MODEL, 3, 1)]
    code, text = _run(env, FakeExtractor(), dry_run=True)
    assert "  held: 0" in text and "  extracted: 1" in text
    assert _line(text, "Held after refusals") == "Held after refusals: none"
    assert _line(text, "Held after failures") == "Held after failures: none"
    status = _status(cfg)
    assert f"Refused papers: 1\n  KA with {MODEL}: 3 held, extracted" in status
    assert "Held after refusals: 0" in status and "Held after failures: 0" in status


def test_an_extracted_paper_with_a_failure_hold_counts_as_extracted_but_is_not_rerun(env, verbose):
    tmp, z, cfg = env
    z.item("KA")
    _run(env, FakeExtractor())
    conn = st.connect(cfg.data_dir / "state.sqlite")
    for _ in range(2):
        st.record_failure(conn, "KA", CURRENT, "FAILED: a rerun failed")
    conn.close()
    code, text = _run(env, FakeExtractor(), dry_run=True)
    assert "  held: 0" in text and "  extracted: 1" in text and "Held after failures: 0" in _status(cfg)
    # A failure hold still blocks a rerun, and the paper keeps its JSON.
    fake = FakeExtractor()
    _run(env, fake, rerun=["KA"])
    assert fake.calls == [] and (cfg.data_dir / "out" / CURRENT / "KA.json").exists()


def test_holds_on_papers_not_extracted_are_listed_apart_with_the_model(env, verbose):
    tmp, z, cfg = env
    z.item("KR")
    z.item("KF")
    fake = FakeExtractor({"KR": REFUSE, "KF": "no_json"})
    for _ in range(3):
        _run(env, fake)
    code, text = _run(env, FakeExtractor(), dry_run=True)
    assert _line(text, "Held after failures") == "Held after failures: KF"
    assert _line(text, "Held after refusals") == f"Held after refusals: KR (on {MODEL})"
    status = _status(cfg)
    assert f"Held after refusals: 1\n  KR (on {MODEL})\n" in status and "Held after failures: 1\n  KF" in status


# --- rerun is not blocked by a refusal hold ---------------------------------------------------------------------

def test_rerun_is_not_blocked_by_a_refusal_hold(env):
    tmp, z, cfg = env
    z.item("KA")
    _refused_then_extracted(env, "KA")
    fake = FakeExtractor()
    _run(env, fake, rerun=["KA"], model=MODEL)
    assert len(fake.calls) == 1 and _json(cfg, "KA")["source"]["model"] == MODEL


def test_a_refused_rerun_leaves_the_earlier_json_and_the_paper_extracted(env, verbose):
    tmp, z, cfg = env
    z.item("KA")
    _refused_then_extracted(env, "KA")
    before = _json(cfg, "KA")
    assert before["source"]["model"] == OPUS5
    code, text = _run(env, FakeExtractor({"KA": REFUSE}), rerun=["KA"], model=MODEL)
    assert "Summary: 0 ok, 0 failed, 1 refused" in text
    assert _json(cfg, "KA") == before
    code, text = _run(env, FakeExtractor(), dry_run=True)
    assert "  extracted: 1" in text and "  held: 0" in text


# --- --refused ------------------------------------------------------------------------------------------------

def test_refused_skips_papers_held_on_the_runs_model_and_lists_them(env):
    tmp, z, cfg = env
    z.item("KA")
    z.item("KB")
    for _ in range(3):
        _run(env, FakeExtractor({"KA": REFUSE}), items=["KA"])
    _run(env, FakeExtractor({"KB": REFUSE}), items=["KB"])
    fake = FakeExtractor()
    code, text = _run(env, fake, refused=True)
    assert [c[2].split("item_key=")[1].split()[0] for c in fake.calls] == ["KB"]
    assert f"KA (held for refusals on {MODEL})" in text
    # Named with --items, a paper held on the run's model is run all the same.
    fake = FakeExtractor()
    _run(env, fake, refused=True, items=["KA"])
    assert len(fake.calls) == 1


def test_refused_takes_no_paper_already_extracted(env):
    tmp, z, cfg = env
    z.item("KA")
    _run(env, FakeExtractor({"KA": REFUSE}))
    _run(env, FakeExtractor(), refused=True, model=OPUS5)
    code, text = _run(env, FakeExtractor(), refused=True, model=MODEL, dry_run=True)
    assert "Queue: 0 of 0 eligible" in text and "Listed but not queued" not in text


def test_the_auto_run_case_a_paper_refused_three_times_is_not_queued_again(env):
    """Each auto run batch is a new `--refused` run: before, it queued the papers its model had just refused."""
    tmp, z, cfg = env
    z.item("KA")
    _run(env, FakeExtractor({"KA": REFUSE}))                      # refused once by the configured model
    refuse = FakeExtractor({"KA": REFUSE})
    for _ in range(3):
        _run(env, refuse, refused=True, model=OPUS5, limit=10)
    assert len(refuse.calls) == 3
    code, text = _run(env, refuse, refused=True, model=OPUS5, limit=10)
    assert len(refuse.calls) == 3 and f"KA (held for refusals on {OPUS5})" in text


# --- rerun --extracted-with -----------------------------------------------------------------------------------

def _library(env) -> None:
    """KA, KB, KC extracted with claude-opus-5 (KA newest), KD with the configured model; KB held for refusals
    on the configured model."""
    tmp, z, cfg = env
    for key, added in (("KA", "2025-04-01"), ("KB", "2025-03-01"), ("KC", "2025-02-01"), ("KD", "2025-01-01")):
        z.item(key, added=f"{added}T00:00:00Z")
    _run(env, FakeExtractor(), items=["KA", "KB", "KC"], model=OPUS5)
    _run(env, FakeExtractor(), items=["KD"])
    conn = st.connect(cfg.data_dir / "state.sqlite")
    for _ in range(3):
        st.record_refusal(conn, "KB", CURRENT, MODEL, "safety check stopped the session")
    conn.close()


def test_extracted_with_dry_run_lists_the_papers_and_skips_held_ones(env):
    tmp, z, cfg = env
    _library(env)
    code, text = _run(env, FakeExtractor(), extracted_with=OPUS5, model=MODEL, dry_run=True)
    assert code == 0 and "Queue: 2 of 2 eligible" in text
    assert text.index(". KA ") < text.index(". KC ") and ". KD " not in text
    assert f"KB (held for refusals on {MODEL})" in text


def test_extracted_with_reruns_with_the_runs_model_and_picks_up_after_a_stop(env):
    tmp, z, cfg = env
    _library(env)
    fake = FakeExtractor({"KC": "limit"})
    code, text = _run(env, fake, extracted_with=OPUS5, model=MODEL)
    assert code == 3 and len(fake.calls) == 2
    assert all(c[c.index("--model") + 1] == MODEL for c in fake.calls)
    assert _json(cfg, "KA")["source"]["model"] == MODEL
    # The stopped paper's earlier JSON is back: still extracted, still written by claude-opus-5.
    assert _json(cfg, "KC")["source"]["model"] == OPUS5
    fake = FakeExtractor()
    code, text = _run(env, fake, extracted_with=OPUS5, model=MODEL)
    assert code == 0 and len(fake.calls) == 1 and "item_key=KC" in fake.calls[0][2]
    fake = FakeExtractor()
    _run(env, fake, extracted_with=OPUS5, model=MODEL)
    assert fake.calls == []


def test_extracted_with_limit(env):
    tmp, z, cfg = env
    _library(env)
    fake = FakeExtractor()
    _run(env, fake, extracted_with=OPUS5, model=MODEL, limit=1)
    assert len(fake.calls) == 1 and "item_key=KA" in fake.calls[0][2]


@pytest.mark.parametrize("argv, says", [
    (["rerun", "--extracted-with", MODEL], "this run's model is"),
    (["rerun", "--extracted-with", OPUS5, "--model", OPUS5], "this run's model is"),
    (["rerun", "--extracted-with", OPUS5, "KA"], "takes no keys"),
    (["rerun", "--extracted-with", OPUS5, "--older-only"], "does not combine with --older-only"),
])
def test_extracted_with_refusals(env, monkeypatch, capsys, argv, says):
    tmp, z, cfg = env
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    assert command.ingest_main(argv, io.StringIO()) == 2               # arguments refused
    assert says in capsys.readouterr().err


def test_extracted_with_parse_only(env, monkeypatch):
    tmp, z, cfg = env
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    argv = ["rerun", "--extracted-with", OPUS5, "--limit", "1", "--parse-only"]
    assert command.ingest_main(argv, io.StringIO()) == 0


def test_shared_pdf_holds_name_only_papers_not_extracted(env, verbose):
    """A shared PDF holds a paper back only while it is not extracted, as every other hold list and the control
    status count it; an extracted paper that shares its PDF is not on hold."""
    tmp, z, cfg = env
    z.item("KA")
    _run(env, FakeExtractor())
    conn = st.connect(cfg.data_dir / "state.sqlite")
    conn.execute("INSERT OR IGNORE INTO items (item_key, in_zotero) VALUES ('KB', 1)")
    conn.execute("UPDATE items SET shared_pdf = 1 WHERE item_key IN ('KA', 'KB')")
    conn.commit()
    conn.close()
    assert "Shared-PDF holds: 1\n  KB\n" in _status(cfg)
