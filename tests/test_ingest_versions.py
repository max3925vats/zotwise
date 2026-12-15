"""A valid JSON at any skill version counts as extracted,
`ingest rerun` moves an older-version paper to the current version, and `ingest status` counts papers per version.
Fake Zotero and fake extractor only; no test runs claude."""

import io
import hashlib
import json
from pathlib import Path

import pytest

from zotwise.ingest import command
from zotwise.ingest import extract as extract_mod
from zotwise.ingest.driver import Options, run_ingest
from zotwise.refs.run import Clients

from ingest_fakes import CURRENT, FIXTURE_060, FakeExtractor, FakeZotero, config
from refs_fakes import FakeCrossref, FakeOpenAlex

OLD = "0.6.0"
assert OLD != CURRENT, "these tests need the pinned skill to be newer than 0.6.0"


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


def _run(env, extractor=None, **opts):
    tmp, z, cfg = env
    out = io.StringIO()
    code = run_ingest(cfg, Options(**opts), fetch=z, extractor=extractor or FakeExtractor(), out=out,
                      refs_clients=Clients(FakeCrossref(), FakeOpenAlex()))
    return code, out.getvalue()


def _put(cfg, version: str, key: str, text=None) -> Path:
    """A JSON at out/<version>/<key>.json with no extractions row, as the 0.5.2 and 0.6.0 sets are."""
    record = json.loads(FIXTURE_060.read_text())
    record["source"]["item_key"] = key
    # Read from the item's own PDF (FakeZotero's default bytes), so the paper is not queued again as a changed
    # PDF.
    record["source"]["pdf_sha256"] = hashlib.sha256(b"%PDF-1.4\n" + key.encode() + b"\n%%EOF\n").hexdigest()
    path = cfg.data_dir / "out" / version / f"{key}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps(record))
    return path


def _keys(fake):
    return [a[2].split("item_key=")[1] for a in fake.calls]


def test_a_version_bump_requeues_nothing(env):
    tmp, z, cfg = env
    for key in ("KOLD", "KNEW", "KBAD"):
        z.item(key)
    old = _put(cfg, OLD, "KOLD")
    _put(cfg, OLD, "KBAD", "{truncated")              # an older JSON that does not parse is no extraction
    before = old.read_bytes()
    fake = FakeExtractor()
    code, text = _run(env, fake)
    assert code == 0 and sorted(_keys(fake)) == ["KBAD", "KNEW"]
    assert old.read_bytes() == before and not (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()
    fake = FakeExtractor()
    _run(env, fake)                                    # and the next run queues nothing at all
    assert fake.calls == []


def test_unverified_current_json_is_set_aside_but_an_older_json_keeps_the_paper_extracted(env):
    tmp, z, cfg = env
    z.item("KOLD")
    _put(cfg, OLD, "KOLD")
    stray = _put(cfg, CURRENT, "KOLD")                 # no extractions row: unverified
    fake = FakeExtractor()
    _run(env, fake)
    assert fake.calls == [] and not stray.exists()
    assert list((cfg.data_dir / "out" / CURRENT / "_invalid").glob("KOLD.*.json"))
    assert (cfg.data_dir / "out" / OLD / "KOLD.json").exists()


def test_rerun_of_an_older_version_paper_writes_the_current_version_and_leaves_the_old_file(env):
    tmp, z, cfg = env
    z.item("KOLD")
    old = _put(cfg, OLD, "KOLD")
    before = old.read_bytes()
    fake = FakeExtractor()
    code, text = _run(env, fake, limit=1, rerun=["KOLD"])
    assert code == 0 and _keys(fake) == ["KOLD"]
    new = cfg.data_dir / "out" / CURRENT / "KOLD.json"
    assert json.loads(new.read_text())["source"]["item_key"] == "KOLD"
    assert old.read_bytes() == before                                  # never moved, never superseded
    assert not (cfg.data_dir / "out" / OLD / "_superseded").exists()
    assert not (cfg.data_dir / "out" / CURRENT / "_superseded").exists()


def test_failed_rerun_of_an_older_version_paper_keeps_only_the_old_file(env):
    tmp, z, cfg = env
    z.item("KOLD")
    old = _put(cfg, OLD, "KOLD")
    before = old.read_bytes()
    code, text = _run(env, FakeExtractor({"KOLD": "no_json"}), limit=1, rerun=["KOLD"])
    assert code == 0 and old.read_bytes() == before
    assert not (cfg.data_dir / "out" / CURRENT / "KOLD.json").exists()


def test_status_counts_papers_per_skill_version_by_newest_json(env):
    tmp, z, cfg = env
    for key in ("K1", "K2", "K3"):
        z.item(key)
    _put(cfg, "0.5.2", "K1")
    _put(cfg, "0.5.2", "K2")
    _put(cfg, OLD, "K2")
    _put(cfg, OLD, "K3")
    _run(env, FakeExtractor(), limit=1, rerun=["K3"])
    out = io.StringIO()
    assert command._status(cfg, out) == 0
    assert f"Papers per skill version (newest JSON per paper): 0.5.2: 1, {OLD}: 1, {CURRENT}: 1\n" in out.getvalue()


def _rerun(env, keys, fake):
    """As `zotwise ingest rerun KEY ...` calls the driver: limit is the number of keys."""
    return _run(env, fake, limit=len(keys), rerun=list(keys))


def test_rerun_of_many_older_version_papers_extracts_every_one_at_the_current_version(env):
    tmp, z, cfg = env
    keys = [f"K{n:02d}" for n in range(26)]
    for key in keys:
        z.item(key)
        _put(cfg, OLD, key)
    fake = FakeExtractor()
    code, text = _rerun(env, keys, fake)
    assert code == 0 and _keys(fake) == keys                          # all 26, in the order given
    assert all((cfg.data_dir / "out" / CURRENT / f"{k}.json").exists() for k in keys)
    assert all((cfg.data_dir / "out" / OLD / f"{k}.json").exists() for k in keys)


def test_rerun_stops_on_a_usage_limit_and_the_same_command_again_reextracts_the_finished_ones(env):
    """Rerun is explicit re-extraction at the current version, so a paper the stopped run already
    brought to the current version is superseded and extracted again, not skipped."""
    tmp, z, cfg = env
    keys = ["KA", "KB", "KC"]
    for key in keys:
        z.item(key)
        _put(cfg, OLD, key)
    code, text = _rerun(env, keys, FakeExtractor({"KB": "limit"}))
    assert "usage or rate limit at KB" in text
    assert (cfg.data_dir / "out" / CURRENT / "KA.json").exists()
    assert not (cfg.data_dir / "out" / CURRENT / "KB.json").exists()
    assert not (cfg.data_dir / "out" / CURRENT / "KC.json").exists()   # never ran; its older JSON still serves
    fake = FakeExtractor()
    code, text = _rerun(env, keys, fake)
    assert code == 0 and _keys(fake) == ["KA", "KB", "KC"]            # KA again
    assert list((cfg.data_dir / "out" / CURRENT / "_superseded").glob("KA.*.json"))


# `ingest rerun --older-only`.

def _older(env, fake=None, keys=(), **opts):
    return _run(env, fake, rerun=list(keys), older_only=True, **opts)


def _tree(root: Path):
    # logs/runs/ left out: every run, a dry run too, writes its log there.
    return {p.relative_to(root).as_posix(): (p.read_bytes() if p.is_file() else "dir") for p in sorted(root.rglob("*"))
            if not p.relative_to(root).as_posix().startswith("logs/runs")}


def test_older_only_after_a_usage_limit_stop_reextracts_nothing_already_current(env):
    tmp, z, cfg = env
    keys = ["KA", "KB", "KC"]
    for key in keys:
        z.item(key)
        _put(cfg, OLD, key)
    code, text = _older(env, FakeExtractor({"KB": "limit"}), keys)
    assert "usage or rate limit at KB" in text and (cfg.data_dir / "out" / CURRENT / "KA.json").exists()
    ka = (cfg.data_dir / "out" / CURRENT / "KA.json").read_bytes()
    fake = FakeExtractor()
    code, text = _older(env, fake, keys)                                # the same command again
    assert code == 0 and _keys(fake) == ["KB", "KC"]
    assert f"KA (already at skill {CURRENT})" in text
    assert (cfg.data_dir / "out" / CURRENT / "KA.json").read_bytes() == ka
    assert not (cfg.data_dir / "out" / CURRENT / "_superseded").exists()


def test_older_only_without_keys_picks_only_older_papers_in_queue_order(env):
    tmp, z, cfg = env
    z.item("KCUR", added="2026-01-01T00:00:00Z")
    z.item("KNEW", added="2026-02-01T00:00:00Z")                        # never extracted: not a rerun
    for key, added in (("KOLD1", "2020-01-01T00:00:00Z"), ("KOLD3", "2025-01-01T00:00:00Z"),
                       ("KOLD2", "2022-01-01T00:00:00Z")):
        z.item(key, added=added)
        _put(cfg, "0.5.2" if key == "KOLD2" else OLD, key)
    _run(env, FakeExtractor(), items=["KCUR"])
    fake = FakeExtractor()
    code, text = _older(env, fake)
    assert code == 0 and _keys(fake) == ["KOLD3", "KOLD2", "KOLD1"]   # newest added first, as in the queue
    assert not (cfg.data_dir / "out" / CURRENT / "KNEW.json").exists()


def test_older_only_limit(env):
    tmp, z, cfg = env
    for key, added in (("KOLD1", "2020-01-01T00:00:00Z"), ("KOLD2", "2025-01-01T00:00:00Z")):
        z.item(key, added=added)
        _put(cfg, OLD, key)
    fake = FakeExtractor()
    _older(env, fake, limit=1)
    assert _keys(fake) == ["KOLD2"]
    fake = FakeExtractor()
    _older(env, fake, limit=1)                                          # the next one, KOLD2 is current now
    assert _keys(fake) == ["KOLD1"]


def test_older_only_dry_run_lists_and_writes_nothing(env):
    tmp, z, cfg = env
    for key in ("KA", "KB"):
        z.item(key)
        _put(cfg, OLD, key)
    _run(env, FakeExtractor(), limit=1, rerun=["KA"])                   # KA at the current version now
    before_data, before_vault = _tree(cfg.data_dir), _tree(cfg.vault_root)
    fake = FakeExtractor()
    code, text = _older(env, fake, ["KA", "KB"], dry_run=True)
    assert code == 0 and fake.calls == [] and "DRY RUN" in text
    assert "Queue: 1 " in text and "  1. KB " in text
    assert f"KA (already at skill {CURRENT})" in text
    assert _tree(cfg.data_dir) == before_data and _tree(cfg.vault_root) == before_vault
    code, text = _older(env, FakeExtractor(), dry_run=True)             # no keys: KB only, nothing skipped
    assert "Queue: 1 " in text and "  1. KB " in text and "already at" not in text


def test_plain_rerun_is_unchanged_and_the_cli_keeps_limit_to_older_only(env, monkeypatch, capsys):
    tmp, z, cfg = env
    z.item("KA")
    _put(cfg, OLD, "KA")
    _run(env, FakeExtractor(), limit=1, rerun=["KA"])
    fake = FakeExtractor()
    _run(env, fake, limit=1, rerun=["KA"])                              # plain rerun: current paper again
    assert _keys(fake) == ["KA"]
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    for argv in (["rerun"], ["rerun", "KA", "--limit", "1"]):
        # Arguments refused are exit 2 in every command, argparse's own errors included.
        assert command.ingest_main(argv, io.StringIO()) == 2


def test_older_only_with_keys_refuses_a_never_extracted_key_and_names_every_key_left_out(env):
    # --older-only moves papers to the current skill; a paper never extracted is new work, which `ingest --items`
    # does, so it is named rather than quietly extracted.
    tmp, z, cfg = env
    z.item("KOLD")
    _put(cfg, OLD, "KOLD")
    z.item("KNEW")
    fake = FakeExtractor()
    code, text = _older(env, fake, ["KNEW", "KOLD", "KGONE"])
    assert code == 0 and _keys(fake) == ["KOLD"]
    assert not (cfg.data_dir / "out" / CURRENT / "KNEW.json").exists()
    assert "KNEW (never extracted; use `ingest --items`)" in text
    assert "KGONE (not in Zotero)" in text
    code, text = _older(env, FakeExtractor(), ["KNEW"], dry_run=True)
    assert "Queue: 0 " in text and "KNEW (never extracted; use `ingest --items`)" in text


def test_older_only_names_every_listed_key_it_leaves_out_with_its_reason(env):
    tmp, z, cfg = env
    z.item("KOLD")
    z.item("KTWO", n_pdfs=2)                         # two PDFs: ineligible
    z.item("KTYPE", item_type="webpage")             # not an eligible type
    z.item("KMISS")
    for key in ("KOLD", "KTWO", "KTYPE", "KMISS"):
        _put(cfg, OLD, key)
    (z.storage / "A0KMISS" / "paper.pdf").unlink()   # the attachment's file is gone
    z.item("KHELD")
    _put(cfg, OLD, "KHELD")
    listed = ["KOLD", "KTWO", "KTYPE", "KMISS", "KHELD"]
    _run(env, FakeExtractor(), limit=0)              # the state database, then KHELD held after failures
    import sqlite3
    conn = sqlite3.connect(cfg.data_dir / "state.sqlite")
    conn.execute("INSERT INTO failures VALUES ('KHELD', ?, 3, 'x', 1)", (CURRENT,))
    conn.commit()
    conn.close()
    for dry in (True, False):
        fake = FakeExtractor()
        code, text = _older(env, fake, listed, dry_run=dry)
        assert code == 0
        left = text.split("Listed but not queued")[1]
        for key in listed[1:]:
            assert f"{key} (" in left, (key, dry)


def test_plain_rerun_dry_run_lists_what_would_rerun_and_writes_nothing(env, monkeypatch):
    tmp, z, cfg = env
    for key in ("KA", "KB"):
        z.item(key)
    _run(env, FakeExtractor(), limit=2)                                 # both extracted at the current version
    conn = __import__("sqlite3").connect(cfg.data_dir / "state.sqlite")
    conn.execute("INSERT INTO failures VALUES ('KB', ?, 3, 'x', 1)", (CURRENT,))
    conn.commit()
    conn.close()
    z.item("KNEW")
    before_data, before_vault = _tree(cfg.data_dir), _tree(cfg.vault_root)
    monkeypatch.setattr(command, "load_config", lambda: cfg)
    monkeypatch.setattr(command, "run_ingest", lambda c, o, **kw: run_ingest(
        c, o, fetch=z, extractor=FakeExtractor(), refs_clients=Clients(FakeCrossref(), FakeOpenAlex()), **kw))
    out = io.StringIO()
    assert command.ingest_main(["rerun", "KA", "KB", "KNEW", "-n"], out) == 0
    text = out.getvalue()
    # As the real plain rerun does: KA again, KNEW refused as never extracted, KB named for its hold.
    assert "DRY RUN" in text and "Queue: 1 " in text and "  1. KA " in text
    assert "KNEW (never extracted; use `ingest --items`)" in text
    assert "Start: model" in text                                       # the model, route and cost line
    assert "KB (held after failures)" in text
    assert _tree(cfg.data_dir) == before_data and _tree(cfg.vault_root) == before_vault


def test_older_only_help_says_a_never_extracted_key_is_refused(capsys):
    with pytest.raises(SystemExit):
        command.ingest_main(["rerun", "--help"], io.StringIO())
    text = " ".join(capsys.readouterr().out.split())
    assert "never extracted is refused" in text and "ingest --items" in text


def test_plain_rerun_refuses_a_never_extracted_key_and_points_to_ingest_items(env):
    # A rerun moves an extracted paper to the current skill; a paper never extracted is a first extraction, which
    # `ingest --items` does with the scope and holds a new paper goes through, so a rerun names it and leaves it.
    tmp, z, cfg = env
    z.item("KOLD")
    _put(cfg, OLD, "KOLD")
    z.item("KNEW")
    for dry in (True, False):
        fake = FakeExtractor()
        code, text = _run(env, fake, limit=2, rerun=["KNEW", "KOLD"], dry_run=dry)
        assert code == 0 and _keys(fake) == ([] if dry else ["KOLD"]), dry
        assert "KNEW (never extracted; use `ingest --items`)" in text, dry
        assert "KNEW" not in text.split("Listed but not queued")[0].split("Queue:")[-1], dry
    assert not (cfg.data_dir / "out" / CURRENT / "KNEW.json").exists()
    fake = FakeExtractor()
    code, text = _run(env, fake, limit=1, rerun=["KNEW"])
    assert code == 0 and fake.calls == [] and "KNEW (never extracted; use `ingest --items`)" in text
