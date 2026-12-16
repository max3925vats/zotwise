"""`zotwise ingest adopt`. Every refusal, and the happy path:
the JSON copied byte for byte, an ok `extractions` row, a run log line with outcome `adopted`, nothing else
changed. Fake Zotero and fake extractor only; no test runs claude."""

import io
import os
import json
import sqlite3
from pathlib import Path
from typing import Any, Dict

import pytest

from zotwise.experiment.plan import skill_hash
from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.adopt import run_adopt
from zotwise.ingest.driver import Options, run_ingest
from zotwise.ingest.skill import SKILL_DIR
from zotwise.lock import LIBRARY_LOCK as LOCK_NAME
from zotwise.refs.run import Clients

from ingest_fakes import CURRENT, FIXTURE_060, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

EXP, ARM = "effort1", "claude-opus-5-5_high_9843d3d0"


@pytest.fixture(autouse=True)
def no_real_claude(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError(f"a test tried to run a subprocess: {args[:1]}")
    monkeypatch.setattr(extract_mod.subprocess, "Popen", refuse)


def _ingest(cfg, z, fake=None, **opts) -> str:
    out = io.StringIO()
    run_ingest(cfg, Options(**opts), fetch=z, extractor=fake or FakeExtractor(), out=out,
               refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return out.getvalue()


def _sha(cfg, key: str) -> str:
    inv = json.loads((cfg.zotero_out_dir / "inventory.json").read_text())
    item = next(i for i in inv["items"] if i["item_key"] == key)
    return next(a["sha256"] for a in item["attachments"] if a.get("is_pdf"))


def _run(cfg, key: str, n: int, **over: Any) -> Dict[str, Any]:
    """An experiment run of `key`: its JSON in the arm folder and its manifest line, ok at the pinned skill."""
    record = json.loads(FIXTURE_060.read_text())
    record["source"].update(item_key=key, pdf_sha256=_sha(cfg, key), extracted_at=f"2026-10-15T0{n}:00:00Z")
    root = cfg.data_dir / "experiments" / EXP
    (root / ARM).mkdir(parents=True, exist_ok=True)
    # Indented on purpose: the copy must keep these exact bytes, not a re-serialisation.
    (root / ARM / f"{key}.{n}.json").write_text(json.dumps(record, indent=3) + "\n")
    line = {"ts": "2026-10-15T09:00:00Z", "run_id": "20261015T080000Z", "item_key": key, "repeat": n, "arm": ARM,
            "model_requested": "claude-opus-5-5", "effort": "high", "skill_version": CURRENT,
            "skill_hash": skill_hash(SKILL_DIR), "skill_dir": "/lab", "models_served": ["claude-opus-5-5"],
            "outcome": "ok", "reason": None, "seconds": 100.0, "sha256_zotero": _sha(cfg, key),
            "sha256_read": _sha(cfg, key), "pages": 7, **over}
    with (root / "manifest.jsonl").open("a") as fh:
        fh.write(json.dumps(line) + "\n")
    return line


@pytest.fixture()
def env(tmp_path: Path):
    """KX extracted by ingest (inventory, state, notes exist); KA and KB not extracted, each with three runs."""
    z = FakeZotero(tmp_path / "Zotero" / "storage")
    (tmp_path / "vault").mkdir()
    for key in ("KX", "KA", "KB"):
        z.item(key)
    cfg = config(tmp_path)
    _ingest(cfg, z, items=["KX"])
    for n in (1, 2, 3):
        _run(cfg, "KA", n)
        _run(cfg, "KB", n)
    return z, cfg


def _adopt(cfg, *pairs, experiment=EXP, arm=ARM):
    out = io.StringIO()
    code = run_adopt(cfg, experiment, arm, list(pairs), out)
    return code, out.getvalue()


def _tree(root: Path) -> Dict[str, Any]:
    # The lock history gains a take and a release on every locked command, so it is left out.
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))
            if not p.relative_to(root).as_posix().startswith("logs/lock_history")}


def _rows(cfg):
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.row_factory = sqlite3.Row
    rows = [dict(r) for r in conn.execute("SELECT * FROM extractions ORDER BY id")]
    conn.close()
    return rows


def _log(cfg):
    return [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]


def test_adopt_copies_byte_for_byte_and_records_an_ok_row_and_an_adopted_log_line(env):
    z, cfg = env
    out_dir = cfg.out_dir / CURRENT
    before_vault, before_rows, before_log = _tree(cfg.vault_root), _rows(cfg), _log(cfg)
    before_data = {k: v for k, v in _tree(cfg.data_dir).items() if k not in ("state.sqlite", "run_log.jsonl")}
    code, text = _adopt(cfg, "KA=2", "KB=3")
    assert code == 0 and f"adopted KA=2 -> {CURRENT}/KA.json" in text
    src = cfg.data_dir / "experiments" / EXP / ARM
    assert (out_dir / "KA.json").read_bytes() == (src / "KA.2.json").read_bytes()
    assert (out_dir / "KB.json").read_bytes() == (src / "KB.3.json").read_bytes()
    # Nothing else changed: two new JSONs, two rows, two log lines; the vault untouched (renders later).
    after = {k: v for k, v in _tree(cfg.data_dir).items() if k not in ("state.sqlite", "run_log.jsonl")}
    assert set(after) - set(before_data) == {f"out/{CURRENT}/KA.json", f"out/{CURRENT}/KB.json"}
    assert all(after[k] == v for k, v in before_data.items())
    assert _tree(cfg.vault_root) == before_vault and not (cfg.data_dir / LOCK_NAME).exists()
    rows = _rows(cfg)
    assert rows[:len(before_rows)] == before_rows and len(rows) == len(before_rows) + 2
    ka = rows[-2]
    assert ka["item_key"] == "KA" and ka["outcome"] == "ok" and ka["skill_version"] == CURRENT
    assert ka["model_requested"] == "claude-opus-5-5" and ka["effort"] == "high" and ka["model_mismatch"] == 0
    assert json.loads(ka["models_served"]) == ["claude-opus-5-5"] and ka["json_path"] == str(out_dir / "KA.json")
    assert ka["sha256_zotero"] == ka["sha256_read"] == _sha(cfg, "KA")
    assert ka["extracted_at"] == "2026-10-15T02:00:00Z"
    log = _log(cfg)
    assert log[:len(before_log)] == before_log and len(log) == len(before_log) + 2
    line = log[-2]
    assert line["outcome"] == "adopted" and line["item_key"] == "KA" and line["pages"] == 7
    assert line["effort"] == "high" and line["served"] == ["claude-opus-5-5"] and line["skill_version"] == CURRENT
    # Adopted papers are verified extractions: the next ingest neither queues nor sets them aside.
    fake = FakeExtractor()
    _ingest(cfg, z, fake)
    assert fake.calls == [] and (out_dir / "KA.json").exists()


def _refused(cfg, pairs, why):
    before = _tree(cfg.data_dir)
    code, text = _adopt(cfg, *pairs)
    assert code == 1 and why in text and "othing adopted" in text, text
    assert _tree(cfg.data_dir) == before          # one refusal adopts nothing


def test_refuses_a_run_whose_outcome_was_not_ok(env):
    z, cfg = env
    _run(cfg, "KA", 2, outcome="model_mismatch")     # the latest line for the run decides
    _refused(cfg, ["KB=1", "KA=2"], "refused KA=2: the run's outcome was model_mismatch, not ok")


def test_refuses_a_run_at_another_skill_version(env):
    z, cfg = env
    _run(cfg, "KA", 1, skill_version="0.6.0")
    _refused(cfg, ["KA=1"], f"the run is at skill 0.6.0, production is pinned at {CURRENT}")


def test_refuses_a_run_whose_skill_hash_differs_from_the_pinned_copy(env):
    z, cfg = env
    _run(cfg, "KA", 1, skill_hash="ab" * 32)
    _refused(cfg, ["KA=1"], "skill hash abababab differs from the pinned copy's")


def test_refuses_when_a_current_version_json_exists(env):
    z, cfg = env
    _refused(cfg, ["KA=1", "KX=1"], "refused KX=1: no manifest line")
    _run(cfg, "KX", 1)
    _refused(cfg, ["KX=1"], f"a current-version JSON already exists: {CURRENT}/KX.json")


def test_refuses_when_the_pdf_changed_since_the_run(env):
    z, cfg = env
    _run(cfg, "KA", 1, sha256_zotero="cd" * 32)
    _refused(cfg, ["KA=1"], "the PDF changed since the run")


def test_refuses_a_paper_not_in_the_inventory_and_a_missing_run(env):
    z, cfg = env
    _refused(cfg, ["KA=4"], "refused KA=4: no manifest line")
    root = cfg.data_dir / "experiments" / EXP
    with (root / "manifest.jsonl").open("a") as fh:
        fh.write(json.dumps({"item_key": "KGONE", "repeat": 1, "arm": ARM, "outcome": "ok",
                             "skill_version": CURRENT, "skill_hash": skill_hash(SKILL_DIR)}) + "\n")
    _refused(cfg, ["KGONE=1"], "not in the current inventory")
    (root / ARM / "KA.1.json").unlink()
    _refused(cfg, ["KA=1"], "the run's JSON is missing or does not parse")


@pytest.mark.parametrize("pairs, arm, why", [
    (["KA"], ARM, "expected KEY=REPEAT"),
    (["KA=0"], ARM, "expected KEY=REPEAT"),
    (["KA=1", "KA=2"], ARM, "named more than once: KA"),
    (["KA=1"], "claude-opus-5-5_low", "no arm 'claude-opus-5-5_low'"),
])
def test_refuses_bad_options(env, pairs, arm, why):
    z, cfg = env
    before = _tree(cfg.data_dir)
    code, text = _adopt(cfg, *pairs, arm=arm)
    assert code == 1 and why in text and "nothing adopted" in text
    assert _tree(cfg.data_dir) == before


def test_takes_the_library_lock(env):
    z, cfg = env
    (cfg.data_dir / LOCK_NAME).write_text(f"pid {os.getpid()} ingest run elsewhere\n")   # a live holder
    code, text = _adopt(cfg, "KA=1")
    assert code == 5 and "holds" in text and not (cfg.out_dir / CURRENT / "KA.json").exists()


def test_cli_routes_adopt(env, monkeypatch):
    z, cfg = env
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    out = io.StringIO()
    assert command.ingest_main(["adopt", "--experiment", EXP, "--arm", ARM, "KA=1"], out) == 0
    assert (cfg.out_dir / CURRENT / "KA.json").exists()


def test_refuses_a_paper_in_an_open_ingest_batch(env):
    # A batch reply arriving later would write that paper's JSON again, so the adopted run would be lost or clash.
    z, cfg = env
    from zotwise.batch_api import BatchStore, Request
    BatchStore(cfg.data_dir, "ingest").record("msgbatch_open", [Request("KA", {}, 0.1, 0.2, {"key": "KA"})])
    _refused(cfg, ["KB=1", "KA=1"], "refused KA=1: in an open ingest Batch API batch")


def test_a_failure_partway_removes_the_json_it_made_and_says_how_many_were_adopted(env, monkeypatch):
    z, cfg = env
    from zotwise.ingest import adopt as adopt_mod
    real = adopt_mod.st.record_extraction

    def fail_on_kb(conn, row, **kw):
        if row["item_key"] == "KB":
            raise sqlite3.OperationalError("disk I/O error")
        return real(conn, row, **kw)

    monkeypatch.setattr(adopt_mod.st, "record_extraction", fail_on_kb)
    out = io.StringIO()
    with pytest.raises(sqlite3.OperationalError):
        run_adopt(cfg, EXP, ARM, ["KA=1", "KB=2"], out)
    text = out.getvalue()
    assert (cfg.out_dir / CURRENT / "KA.json").exists()          # adopted before the failure, with its row
    assert not (cfg.out_dir / CURRENT / "KB.json").exists()      # the copy this pair made is gone
    assert "1 of 2 pairs adopted" in text and "KB=2" in text
    assert [r["item_key"] for r in _rows(cfg) if r["reason"] and r["reason"].startswith("adopted")] == ["KA"]


def test_a_failure_never_removes_a_json_it_did_not_make(env, monkeypatch):
    z, cfg = env
    from zotwise.ingest import adopt as adopt_mod
    dest = cfg.out_dir / CURRENT / "KA.json"

    def appeared(conn, cfg_, pick, version, run_id, origin, *rest):
        dest.write_text("written by someone else\n")     # appeared between the check and the copy
        return real(conn, cfg_, pick, version, run_id, origin, *rest)

    real = adopt_mod._adopt_one
    monkeypatch.setattr(adopt_mod, "_adopt_one", appeared)
    with pytest.raises(FileExistsError):
        run_adopt(cfg, EXP, ARM, ["KA=1"], io.StringIO())
    assert dest.read_text() == "written by someone else\n"


def test_a_refused_pair_and_nothing_adopted_go_to_stderr(env, capsys):
    z, cfg = env
    assert run_adopt(cfg, EXP, ARM, ["KX=1"], None) == 1         # KX already has a current-version JSON
    got = capsys.readouterr()
    assert "refused KX=1" in got.err and "othing adopted" in got.err
    assert "refused" not in got.out and "othing adopted" not in got.out


class _CommitFails:
    """A state connection whose commit fails once KB's row is in: the disk filled between the row and the commit."""

    def __init__(self, conn):
        self._conn, self.kb = conn, False

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, *args):
        if args and "KB" in (args[0] if isinstance(args[0], (list, tuple)) else ()):
            self.kb = True
        return self._conn.execute(sql, *args)

    def commit(self):
        if self.kb:
            raise sqlite3.OperationalError("database or disk is full")
        return self._conn.commit()


def test_a_failed_commit_leaves_no_adopted_log_line(env, monkeypatch):
    z, cfg = env
    from zotwise.ingest import adopt as adopt_mod
    real = adopt_mod.st.connect
    monkeypatch.setattr(adopt_mod.st, "connect", lambda path: _CommitFails(real(path)))
    with pytest.raises(sqlite3.OperationalError):
        run_adopt(cfg, EXP, ARM, ["KA=1", "KB=2"], io.StringIO())
    assert not (cfg.out_dir / CURRENT / "KB.json").exists()
    lines = [json.loads(x) for x in (cfg.data_dir / "run_log.jsonl").read_text().splitlines()]
    assert [x["item_key"] for x in lines if x.get("outcome") == "adopted"] == ["KA"]


def test_a_log_line_that_cannot_be_written_keeps_the_committed_pair(env, monkeypatch):
    z, cfg = env
    from zotwise.ingest import adopt as adopt_mod

    def no_log(path, line):
        raise OSError("read-only file system")
    monkeypatch.setattr(adopt_mod, "append_log", no_log)
    out = io.StringIO()
    code = run_adopt(cfg, EXP, ARM, ["KA=1"], out)
    # The row is committed and the JSON stays, as an ingest run keeps a recorded paper whose log line failed.
    assert code == 0 and (cfg.out_dir / CURRENT / "KA.json").exists()
    assert [r["item_key"] for r in _rows(cfg) if r["reason"] and r["reason"].startswith("adopted")] == ["KA"]
    assert "run log line" in out.getvalue()


def test_an_interrupt_after_the_commit_says_the_pair_was_kept(env, monkeypatch):
    z, cfg = env
    from zotwise.ingest import adopt as adopt_mod

    def interrupted(path, line):
        raise KeyboardInterrupt()
    monkeypatch.setattr(adopt_mod, "append_log", interrupted)
    out = io.StringIO()
    with pytest.raises(KeyboardInterrupt):
        run_adopt(cfg, EXP, ARM, ["KA=1"], out)
    # The row and the JSON were committed before the log line, so they stay; the message must not say otherwise.
    assert (cfg.out_dir / CURRENT / "KA.json").exists()
    assert [r["item_key"] for r in _rows(cfg) if r["reason"] and r["reason"].startswith("adopted")] == ["KA"]
    text = out.getvalue()
    assert "nothing of that pair was kept" not in text
    assert "KA=1" in text and "JSON and row were kept" in text
