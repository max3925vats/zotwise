"""Every command that takes a lock stops with exit 5 while another run holds it, and starts nothing: the scripts
and the app read 5 as "another zotwise run holds a lock". Each command runs through the CLI, on a config of its
own, while this test holds the lock it needs."""

import os
from pathlib import Path

import pytest

from zotwise import cli, config as config_mod
from zotwise.lock import DISCOVERY, LIBRARY, locks

# (argv, the lock it needs). The rest of each command is faked by the empty library: the lock comes first.
COMMANDS = [
    (["summaries", "--route", "subscription"], LIBRARY),
    (["equations", "fill"], LIBRARY),
    (["db", "build"], LIBRARY),
    (["refs", "resolve"], LIBRARY),
    (["all"], LIBRARY),
    (["zotero", "inventory"], LIBRARY),
    (["merges", "accept", "m1"], LIBRARY),
    (["merges", "revert", "m1"], LIBRARY),
    (["discovery", "triage"], DISCOVERY),
    (["discovery", "labels", "sync"], DISCOVERY),
    (["discovery", "add-ticked"], DISCOVERY),
    (["discovery", "backfill", "rank", "--no-enrich"], DISCOVERY),
    (["discovery", "explore", "migrate"], DISCOVERY),
    (["experiment", "consolidate", "--name", "held", "--repeats", "1"], LIBRARY),
    (["experiment", "summaries", "--name", "held", "--concepts", "x"], LIBRARY),
    (["experiment", "equations", "--name", "held", "--keys", "K"], LIBRARY),
]


@pytest.fixture
def cfg_file(tmp_path: Path, monkeypatch) -> Path:
    vault, data = tmp_path / "vault", tmp_path / "data"
    vault.mkdir()
    data.mkdir()
    path = tmp_path / "config.toml"
    path.write_text(f'vault_root = "{vault}"\ndata_dir = "{data}"\nzotero_api = "http://127.0.0.1:9/api"\n'
                    f'zotero_data_dir = "{tmp_path / "zotero"}"\nmodel = "claude-opus-5-5"\n'
                    'effort = "high"\ndiscovery_add_collection = "Add"\n', encoding="utf-8")
    # The library snapshot the discovery commands read before they take the lock.
    (data / "zotero").mkdir()
    (data / "zotero" / "inventory.json").write_text('{"items": [], "collections": []}', encoding="utf-8")
    # The corpus folder `all` renders: it checks for one before it takes the lock.
    (data / "out").mkdir()
    # Every module calls the same load_config; its default path is this test's file.
    monkeypatch.setattr(config_mod.load_config, "__defaults__", (path,))
    return data


@pytest.mark.parametrize("argv, domain", COMMANDS, ids=[" ".join(a[:3]) for a, _ in COMMANDS])
def test_a_held_lock_stops_the_command_with_exit_5(cfg_file, capsys, monkeypatch, argv, domain):
    if argv[:2] == ["discovery", "add-ticked"]:
        # add-ticked asks Zotero (at zotero_api's host and port) before it takes the lock: a fake that answers,
        # so the test never depends on a Zotero running on this machine.
        from zotwise.discovery import command
        from zotwise.discovery.adds.run import Deps
        monkeypatch.setattr(command, "add_deps", lambda: Deps(send=lambda *a: (200, {"Zotero-Server-ID": "s"}, "{}"),
                                                             opener=lambda: None, sleep=lambda s: None))
    # Some commands look for the `claude` command (and equations fill for poppler's pdftoppm) before they take the
    # lock. Stand-ins on PATH that fail if run, so the test does not depend on either being installed (CI has
    # neither) and nothing starts.
    bin_dir = cfg_file.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    # Each stand-in leaves a marker when run, so "starts nothing" is checked, not only the exit code.
    started = cfg_file.parent / "started"
    for tool in ("claude", "pdftoppm"):
        fake = bin_dir / tool
        fake.write_text(f"#!/bin/sh\necho {tool} >> '{started}'\nexit 99\n", encoding="utf-8")
        fake.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}")
    # The discovery commands that write the library too take both locks, library first, so holding the
    # discovery lock stops them as well.
    with locks(cfg_file, (domain,), "another run", lambda m: None):
        code = cli.main(argv)
    seen = capsys.readouterr()
    assert code == 5, f"{argv}: exit {code}\n{seen.out}\n{seen.err}"
    assert not started.exists(), f"{argv} ran {started.read_text()}"


def _held(cfg_file, domain, argv, capsys):
    with locks(cfg_file, (domain,), "another run", lambda m: None):
        code = cli.main(argv)
    seen = capsys.readouterr()
    return code, seen.out, seen.err


def test_an_explore_pull_stops_with_exit_5_at_either_lock_and_asks_nothing(cfg_file, capsys, monkeypatch):
    # A seed added today, so the pull gets past its seed check to the locks (it takes both, library first).
    from datetime import datetime, timezone
    from zotwise.discovery.explore import command as explore
    item = {"item_key": "K1", "title": "A seed", "doi": "10.1/seed", "item_type": "journalArticle",
            "date_added": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")}
    (cfg_file / "zotero" / "inventory.json").write_text(
        __import__("json").dumps({"items": [item], "collections": []}), encoding="utf-8")
    asked = []
    monkeypatch.setattr(explore, "openalex_client", lambda key: asked.append(key) or object())
    monkeypatch.setattr(explore, "_estimate_then_pull", lambda *a, **k: pytest.fail("pulled under a held lock"))
    for domain in (LIBRARY, DISCOVERY):
        code, out, err = _held(cfg_file, domain, ["discovery", "explore", "--recent", "7"], capsys)
        assert code == 5, out + err
        assert "another run" in err, err


def test_an_explore_triage_stops_with_exit_5_and_starts_no_session(cfg_file, capsys, monkeypatch):
    from zotwise.discovery.explore import command as explore, triage as explore_triage
    monkeypatch.setattr(explore, "_triage_run", lambda *a, **k: pytest.fail("triaged under a held lock"))
    # The weekly run's window refuses explore triage before it reaches the lock: never inside it here, whatever day
    # and time zone the tests run in.
    monkeypatch.setattr(explore_triage, "weekly_window", lambda cfg, now: None)
    code, out, err = _held(cfg_file, DISCOVERY, ["discovery", "explore", "triage", "Some run"], capsys)
    assert code == 5, out + err
    assert "another run" in err, err


def test_add_ticked_stops_with_exit_5_while_the_library_lock_is_held(cfg_file, capsys, monkeypatch):
    # It writes Zotero, whose snapshot the library runs read, so it takes the library lock too, library first.
    from zotwise.discovery import command
    from zotwise.discovery.adds.run import Deps
    sent = []
    monkeypatch.setattr(command, "add_deps", lambda: Deps(
        send=lambda *a: sent.append(a) or (200, {"Zotero-Server-ID": "s"}, "{}"),
        opener=lambda: None, sleep=lambda s: None))
    code, out, err = _held(cfg_file, LIBRARY, ["discovery", "add-ticked"], capsys)
    assert code == 5, out + err
    assert not any(str(a[0]).upper() == "POST" for a in sent), sent
